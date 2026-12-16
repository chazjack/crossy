"""The puzzle library: fetch each puzzle once, keep about three months of history, warn on failures.

    lib = Library()                      # data folder from crossy.store.default_root()
    lib.refresh()                        # check enabled series for new puzzles (skips if checked recently)
    lib.recent()                         # summaries, newest first, last 92 days
    lib.older("guardian-quick", page=3)  # further back, one listing page at a time
    lib.get("guardian-quick-17648")      # full puzzle data (fetched and saved if new)
    lib.sheet(["guardian-quick-17648", "guardian-quick-cryptic-138"], answers=False)
    lib.warnings()                       # anything the website should warn about
"""
from __future__ import annotations

import datetime as dt
import threading
from concurrent.futures import ThreadPoolExecutor

from . import blog as blogmod
from . import pdf as pdfmod
from . import sources as srcmod
from .sources import FetchError, NotFound
from .sources.base import now_iso
from .store import Store, is_persistent

HISTORY_DAYS = 92             # about three months
MAX_PAGES = 8                 # listing pages read per refresh, at most (20 puzzles each)
STALE_AFTER = 30 * 60         # seconds before a series is checked again
RETRY_AFTER_ERROR = 5 * 60
BLOG_RECHECK = 3 * 3600       # seconds before looking again for a Fifteensquared post not found yet
BLOG_GIVE_UP_DAYS = 60        # stop looking for a post this long after the puzzle came out
SHEET_WORKERS = 4             # puzzles looked up at once when making a sheet (kind to the sites)


def _parse_time(s):
    try:
        return dt.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


class Library:
    def __init__(self, store=None, sources=None, enabled=None, history_days=HISTORY_DAYS,
                 stale_after=STALE_AFTER, workers=3, today=None, blog=None):
        self.store = store or Store()
        # The Fifteensquared blog explains the answers. It's on by default for the real Guardian
        # series; a library built with other sources (tests) only uses one if given it.
        self.blog = blog if blog is not None else (blogmod.Fifteensquared() if sources is None else None)
        self.sources = sources or srcmod.ALL
        self.enabled = enabled or [k for k in srcmod.enabled_keys() if k in self.sources]
        self.history_days = history_days
        self.stale_after = stale_after
        self.workers = workers
        self._today = today
        self._locks = {k: threading.RLock() for k in self.sources}
        self._state_lock = threading.Lock()
        self._indexes = {}

    # ------------------------------------------------------------ helpers
    def today(self):
        return self._today() if callable(self._today) else (self._today or dt.date.today())

    def source(self, key):
        try:
            return self.sources[key]
        except KeyError:
            raise KeyError(f"unknown puzzle source {key!r}")

    def split_id(self, pid):
        key, _, num = str(pid).rpartition("-")
        if not num.isdigit() or key not in self.sources:
            raise KeyError(f"not a puzzle id: {pid!r}")
        return self.sources[key], int(num)

    def _index(self, key):
        if key not in self._indexes:
            self._indexes[key] = self.store.read_index(key)
        return self._indexes[key]

    def _save_index(self, key):
        self.store.write_index(key, self._indexes[key])

    @staticmethod
    def _summary_fields(p):
        return {
            "title": p["title"], "setter": p.get("setter"), "date": p.get("date"),
            "cols": p["cols"], "rows": p["rows"], "clues": len(p["entries"]),
            "has_tricks": bool(p.get("instructions")),
            "solution_available": bool(p.get("solution_available")),
            "solution_date": p.get("solution_date"), "url": p.get("url"),
            "explained": blogmod.has_explanations(p),
            "blog_url": (p.get("blog") or {}).get("url"),
        }

    # ------------------------------------------------------------ fetching
    def _fetch_and_save(self, src, number):
        """Fetch one puzzle, save its data and its own PDF, record it in the index."""
        return self._save_fetched(src, number, src.fetch(number))

    def _save_fetched(self, src, number, puz):
        old = self.store.read_puzzle(src.key, number) or {}
        if old.get("blog"):                       # keep a Fifteensquared write-up we already have
            blogmod.apply(puz, old["blog"], old["blog"].get("clues") or {})
            puz["blog"] = old["blog"]
        self.store.write_puzzle(puz)
        try:
            self.store.write_pdf(src.key, number, pdfmod.build_pdf([puz]))
        except pdfmod.LayoutError:
            pass                                  # still listed; sheet() reports the problem
        idx = self._index(src.key)
        idx["puzzles"][str(number)] = self._summary_fields(puz)
        idx["failed"].pop(str(number), None)
        return puz

    def _ensure(self, src, numbers, stop_before=None):
        """Fetch the numbers not saved yet, newest first, in small parallel batches.
        Stops after a batch that reaches a puzzle older than stop_before (a date)."""
        idx = self._index(src.key)
        todo = [n for n in sorted(numbers, reverse=True) if str(n) not in idx["puzzles"]]
        if stop_before:
            # numbers rise with dates, so anything below a puzzle already known to be too old is too old
            old = [int(n) for n, info in idx["puzzles"].items()
                   if info.get("date") and info["date"] < stop_before.isoformat()]
            if old:
                todo = [n for n in todo if n > max(old)]
        for i in range(0, len(todo), self.workers):
            batch = todo[i:i + self.workers]
            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                results = list(ex.map(lambda n: self._try_fetch(src, n), batch))
            if stop_before and any(p and p.get("date") and p["date"] < stop_before.isoformat()
                                   for p in results):
                break

    def _try_fetch(self, src, number):
        try:
            return self._fetch_and_save(src, number)
        except FetchError as e:
            self._index(src.key)["failed"][str(number)] = {"error": str(e), "at": now_iso()}
        except Exception as e:                    # keep one bad puzzle from breaking the listing
            self._index(src.key)["failed"][str(number)] = {"error": f"{type(e).__name__}: {e}", "at": now_iso()}
        return None

    # ------------------------------------------------------------ refresh
    def _is_fresh(self, idx):
        checked = _parse_time(idx.get("checked_at"))
        if not checked:
            return False
        age = (dt.datetime.now(dt.timezone.utc) - checked).total_seconds()
        return age < (RETRY_AFTER_ERROR if idx.get("error") else self.stale_after)

    def refresh(self, keys=None, force=False):
        """Check series for new puzzles and fetch the ones not saved yet (about three months back)."""
        for key in keys or self.enabled:
            src = self.source(key)
            with self._locks[key]:
                idx = self._index(key)
                if not force and self._is_fresh(idx):
                    continue
                cutoff = self.today() - dt.timedelta(days=self.history_days)
                seen = set()
                try:
                    for page in range(1, MAX_PAGES + 1):
                        nums = src.list_page(page)
                        if not nums:
                            break
                        seen.update(nums)
                        self._ensure(src, nums, stop_before=cutoff)
                        dates = [idx["puzzles"][str(n)]["date"] for n in nums
                                 if str(n) in idx["puzzles"] and idx["puzzles"][str(n)].get("date")]
                        if dates and min(dates) < cutoff.isoformat():
                            break
                        if not dates:             # nothing on this page could be fetched
                            break
                    if seen:                      # forget failures the listing no longer shows
                        for n in list(idx["failed"]):
                            if int(n) not in seen and int(n) >= min(seen):
                                idx["failed"].pop(n)
                    idx["error"] = None
                    idx["refreshed_at"] = now_iso()
                except FetchError as e:
                    idx["error"] = str(e)
                except Exception as e:
                    idx["error"] = f"{type(e).__name__}: {e}"
                idx["checked_at"] = now_iso()
                self._save_index(key)

    def older(self, key, page):
        """Fetch (once) and list the puzzles on one page of a series' listing, for going further back."""
        src = self.source(key)
        with self._locks[key]:
            nums = src.list_page(page)
            self._ensure(src, nums)
            self._save_index(key)
        return [s for s in (self._summary(key, n) for n in nums) if s]

    # ------------------------------------------------------------ lookups
    def _summary(self, key, number):
        src = self.source(key)
        info = self._index(key)["puzzles"].get(str(number))
        if not info:
            return None
        pid = src.puzzle_id(number)
        out = {"id": pid, "source": key, "source_name": src.name, "publication": src.publication,
               "kind": src.kind, "number": int(number)}
        out.update(info)
        if info.get("date"):
            out["date_label"] = pdfmod.date_label(info, "short")
        out["answers_due"] = bool(not info.get("solution_available") and info.get("solution_date")
                                  and info["solution_date"] <= self.today().isoformat())
        out["last_downloaded"] = self._downloads().get(pid)
        return out

    def recent(self, days=None, keys=None):
        """Summaries of saved puzzles from the last `days` days, newest first."""
        days = self.history_days if days is None else days
        since = (self.today() - dt.timedelta(days=days)).isoformat()
        out = []
        order = {k: i for i, k in enumerate(self.enabled)}
        for key in keys or self.enabled:
            for num in self._index(key)["puzzles"]:
                s = self._summary(key, num)
                if s and (s.get("date") or "") >= since:
                    out.append(s)
        out.sort(key=lambda s: (s.get("date") or "", -order.get(s["source"], 99), s["number"]), reverse=True)
        return out

    def get(self, pid, explain=False):
        """Full puzzle data. Fetched and saved if new; fetched again once its answers are due.
        explain=True also looks for its Fifteensquared write-up (see explain())."""
        puz = self._get(pid)
        return self.explain(puz) if explain else puz

    def _blog_due(self, puz):
        if not self.blog or not blogmod.supports(puz) or blogmod.has_explanations(puz):
            return False
        if puz.get("date"):
            d = dt.date.fromisoformat(puz["date"])
            if d > self.today() or (self.today() - d).days > BLOG_GIVE_UP_DAYS:
                return False
        checked = _parse_time(puz.get("blog_checked_at"))
        return not checked or (dt.datetime.now(dt.timezone.utc) - checked).total_seconds() >= BLOG_RECHECK

    def explain(self, puz):
        """Add the puzzle's Fifteensquared answers and explanations, if it's been blogged.
        Its answers replace the Guardian's. Checked at most every few hours; never raises."""
        if not self._blog_due(puz):
            return puz
        src = self.source(puz["source"])
        # Look it up without holding the series lock, so several puzzles can be looked up at once.
        puz["blog_checked_at"] = now_iso()
        puz.pop("blog_error", None)
        try:
            post = self.blog.find(puz)
            if post:
                blogmod.apply(puz, post, blogmod.parse(post.pop("html", ""), puz))
        except FetchError as e:
            puz["blog_error"] = str(e)
        except Exception as e:                    # a strange post mustn't break the sheet
            puz["blog_error"] = f"{type(e).__name__}: {e}"
        with self._locks[src.key]:
            self.store.write_puzzle(puz)
            idx = self._index(src.key)
            if str(puz["number"]) in idx["puzzles"]:
                idx["puzzles"][str(puz["number"])] = self._summary_fields(puz)
                self._save_index(src.key)
        return puz

    def _get(self, pid):
        # The series lock covers reading and saving; the fetch itself happens outside it, so a
        # sheet can fetch several puzzles from the same series at once.
        src, number = self.split_id(pid)
        with self._locks[src.key]:
            puz = self.store.read_puzzle(src.key, number)
        if puz and not (not puz.get("solution_available") and puz.get("solution_date")
                        and puz["solution_date"] <= self.today().isoformat()):
            return puz
        try:
            fresh = src.fetch(number)
        except NotFound:
            if puz:
                return puz
            raise
        except FetchError as e:
            if puz:
                return puz                        # keep the copy we have
            with self._locks[src.key]:
                self._index(src.key)["failed"][str(number)] = {"error": str(e), "at": now_iso()}
                self._save_index(src.key)
            raise
        with self._locks[src.key]:
            puz = self._save_fetched(src, number, fresh)
            self._save_index(src.key)
        return puz

    def puzzle_pdf(self, pid):
        """The single-puzzle PDF saved when the puzzle was fetched (rebuilt if missing)."""
        src, number = self.split_id(pid)
        data = self.store.read_pdf(src.key, number)
        if data is None:
            data = pdfmod.build_pdf([self.get(pid)])
            self.store.write_pdf(src.key, number, data)
        return data

    def latest_id(self, key, use_index=True):
        """The newest puzzle in a series, or None if it can't be found."""
        src = self.source(key)
        idx = self._index(key)
        if use_index and idx["puzzles"]:
            best = max(idx["puzzles"].items(), key=lambda kv: (kv[1].get("date") or "", int(kv[0])))
            return src.puzzle_id(best[0])
        try:
            nums = src.list_page(1)
        except FetchError as e:
            with self._locks[key]:
                idx["error"] = str(e)
                idx["checked_at"] = now_iso()
                self._save_index(key)
            return None
        return src.puzzle_id(max(nums)) if nums else None

    # ------------------------------------------------------------ sheets
    def sheet(self, ids, answers=False):
        """(pdf_bytes, filename, notes) for the puzzles, sorted by type (the sources' order),
        then newest first within a type.
        Raises FetchError/KeyError naming the puzzle that couldn't be fetched."""
        ids = list(ids)
        # Fetch and look up answers for several puzzles at once; results keep the order given,
        # and the first failure (in that order) is raised as before.
        with ThreadPoolExecutor(max_workers=max(1, min(SHEET_WORKERS, len(ids)))) as ex:
            puzzles = list(ex.map(lambda pid: self.get(pid, explain=answers), ids))
        puzzles = pdfmod.print_order(puzzles, list(self.sources))
        notes = []
        if answers:
            missing = [p["title"] for p in puzzles if not pdfmod.has_answers(p)]
            if missing:
                notes.append("Answers aren't published yet for " + ", ".join(missing) + ".")
            unexplained = [p["title"] for p in puzzles if pdfmod.has_answers(p) and self.blog
                           and blogmod.supports(p) and not blogmod.has_explanations(p)]
            if unexplained:
                notes.append("No Fifteensquared explanations yet for " + ", ".join(unexplained) +
                             ", so those answers are the Guardian's.")
        data = pdfmod.build_pdf(puzzles, answers=answers)
        name = "crossy_" + "_".join(f"{self.sources[p['source']].short}{p['number']}" for p in puzzles)
        if answers and any(pdfmod.has_answers(p) for p in puzzles):
            name += "_answers"
        return data, name + ".pdf", notes

    # ------------------------------------------------------------ downloads ("already printed")
    def _downloads(self):
        if not hasattr(self, "_state"):
            self._state = self.store.read_state()
        return self._state["downloads"]

    def record_download(self, ids):
        with self._state_lock:
            d = self._downloads()
            stamp = now_iso()
            for pid in ids:
                d[pid] = stamp
            self.store.write_state(self._state)

    # ------------------------------------------------------------ warnings
    def warnings(self, keys=None):
        """Problems worth showing on the website: [{"level", "source", "puzzle", "message"}]."""
        out = []
        if not is_persistent():
            out.append({"level": "info", "source": None, "puzzle": None,
                        "message": "Puzzles are only kept until the site next goes to sleep. "
                                   "Add a Railway volume to keep them."})
        if self.store.write_error:
            out.append({"level": "warning", "source": None, "puzzle": None,
                        "message": "Couldn't save puzzles to disk, so they'll be fetched again next "
                                   f"time: {self.store.write_error}"})
        for key in keys or self.enabled:
            src, idx = self.source(key), self._index(key)
            if idx.get("error"):
                out.append({"level": "warning", "source": key, "puzzle": None,
                            "message": f"Couldn't check for new {src.name} puzzles: {idx['error']}"})
            for num, f in sorted(idx["failed"].items(), key=lambda kv: -int(kv[0])):
                out.append({"level": "warning", "source": key, "puzzle": src.puzzle_id(num),
                            "message": f"Couldn't fetch {src.name} No {int(num):,}: {f.get('error')}"})
        return out

    def status(self):
        """Per-series state, for the API."""
        out = []
        for key in self.enabled:
            src, idx = self.source(key), self._index(key)
            info = src.info()
            info.update({"checked_at": idx.get("checked_at"), "refreshed_at": idx.get("refreshed_at"),
                         "error": idx.get("error"), "saved": len(idx["puzzles"]),
                         "failed": len(idx["failed"])})
            out.append(info)
        return out
