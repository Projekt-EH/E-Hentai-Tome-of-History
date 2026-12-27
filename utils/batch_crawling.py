# E-Hentai Tome of History - a gallery comment fetcher and preserver for E-Hentai
# Copyright (C) 2026  Projekt-EH & AXIS5(AXIS5hacker)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import json

from mongoutils import DataBuffer, get_comment_deletion_tracker
from .batch_gallery_list import collect_uploader_gallery_urls
from .urlfetch import *
from .crawl import crawl_comments
from .result import print_single_gallery_result
from .worker_monitor import worker, worker_output


def active_urls(urls):
    for item in enumerate(urls, start=1):
        if ban_detected():
            break
        yield item


@contextmanager
def flush_on_ban(data_buffer):
    try:
        yield
    except TemporaryIPBan:
        # The executor has joined all running workers before we save partial results.
        data_buffer.flush()
        raise


# ==================== Crawl orchestration ====================
def crawl_uploader_galleries(uploader_url: str, page_depth=None, max_workers=15, client=None, gallery_filter=None):
    gallery_urls = collect_uploader_gallery_urls(uploader_url, page_depth)
    if gallery_filter is not None:
        gallery_urls = gallery_filter(gallery_urls)

    total = len(gallery_urls)
    success = 0
    failed = 0
    total_comments = 0
    failed_items = []
    items = []

    if client is None:
        raise ValueError("A MongoDB client is required for batch crawling.")

    data_buffer = DataBuffer(client)

    # Comment deletion detection for the whole batch: snapshot the comment IDs we already store
    # for every gallery of the list before the first request is made, so that all comparisons of
    # this run are made against one consistent database state. Galleries that fail to crawl are
    # never compared, and a gallery whose newest version is a different gallery gets its own
    # just-in-time snapshot (see CommentDeletionTracker.snapshot_for).
    deletion_tracker = get_comment_deletion_tracker(client)
    if deletion_tracker is not None:
        gallery_ids = []
        for gallery_url in gallery_urls:
            key = extract_gallery_key(gallery_url)
            if key:
                gallery_ids.append(key[0])
        snapshotted = deletion_tracker.prefetch(gallery_ids)
        print(f"Comment deletion check: snapshotted existing comments of {snapshotted} gallery/galleries.")

    print(f"Discovered {total} galleries.")

    @worker
    def process_gallery(args):
        index, gallery_url = args
        check_ban()
        key = extract_gallery_key(gallery_url)
        gallery_id = key[0] if key else None

        print(f"[{index}/{total}] Crawl gallery {gallery_id}: {gallery_url}")
        crawl_result = crawl_comments(client, gallery_url, data_buffer=data_buffer, deletion_tracker=deletion_tracker)

        if crawl_result and crawl_result.get("success"):
            comment_count = crawl_result.get("comments", 0)
            deletion = crawl_result.get("deletion") or {}
            result = {
                "gallery_id": crawl_result.get("gallery_id") or gallery_id,
                "url": gallery_url,
                "status": "success",
                "comments": comment_count,
                "deleted_comments": deletion.get("deleted", 0),
                "marked_deleted_comments": deletion.get("marked", 0),
                "reason": None
            }
        else:
            reason = crawl_result.get("error") if crawl_result else "unknown_error"
            result = {
                "gallery_id": gallery_id,
                "url": gallery_url,
                "status": "failed",
                "comments": 0,
                "reason": reason
            }
        sleep_with_jitter()
        return result

    with flush_on_ban(data_buffer), worker_output(), ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="gallery") as executor:
        future_to_url = {
            executor.submit(process_gallery, (index, url)): url
            for index, url in active_urls(gallery_urls)
        }
        for future in as_completed(future_to_url):
            try:
                item = future.result()
            except TemporaryIPBan:
                for pending in future_to_url:
                    pending.cancel()
                raise
            items.append(item)
            if item["status"] == "success":
                success += 1
                total_comments += item["comments"]
            else:
                failed += 1
                failed_items.append({
                    "gallery_id": item["gallery_id"],
                    "url": item["url"],
                    "reason": item["reason"]
                })

    total_deleted_comments = sum(item.get("deleted_comments", 0) for item in items if item["status"] == "success")
    total_marked_deleted = sum(item.get("marked_deleted_comments", 0) for item in items if item["status"] == "success")

    report = {
        "discovered": total,
        "succeeded": success,
        "failed": failed,
        "total_comments": total_comments,
        "total_deleted_comments": total_deleted_comments,
        "total_marked_deleted_comments": total_marked_deleted,
        "failed_items": failed_items,
        "items": items
    }

    data_buffer.flush()
    db_stats = data_buffer.get_stats()
    report["db_stats"] = db_stats
    report["deletion_stats"] = deletion_tracker.get_stats() if deletion_tracker is not None else None

    return report


# ==================== Gallery-list crawling ====================
def crawl_gallery_urls(urls, client, label: str = "Gallery", max_workers: int = 1, gallery_filter=None):
    """
    Crawl a list of gallery URLs.

    Used by the interactive mode (one URL per line), by auto-mode gallery jobs, and by the
    mode-5 re-crawl. All URLs share a single DataBuffer and a single comment-deletion
    snapshot that is taken before the first request, i.e. the same batch semantics as
    crawling an uploader/listing URL. With ``max_workers`` > 1 the galleries are requested
    concurrently; one single-gallery report is printed per URL, and the data is flushed when
    the list is done.

    Returns the deletion-check statistics (or None when the check is switched off).
    """
    if client is None:
        raise ValueError("A MongoDB client is required for gallery crawling.")

    if gallery_filter is not None:
        urls = gallery_filter(urls)

    data_buffer = DataBuffer(client)

    # Deletion detection for the whole list: snapshot the comments we already store for every
    # gallery before the first request, exactly like an uploader/listing crawl does.
    deletion_tracker = get_comment_deletion_tracker(client)
    if deletion_tracker is not None:
        gallery_ids = []
        for url in urls:
            key = extract_gallery_key(url)
            if key:
                gallery_ids.append(key[0])
        snapshotted = deletion_tracker.prefetch(gallery_ids)
        print(f"Comment deletion check: snapshotted existing comments of {snapshotted} gallery/galleries.")

    total = len(urls)
    workers = max(1, min(int(max_workers or 1), total)) if total else 1

    @worker
    def crawl_one(index, url):
        check_ban()
        try:
            result = crawl_comments(
                client, url, data_buffer=data_buffer, deletion_tracker=deletion_tracker
            )
        except TemporaryIPBan:
            raise
        except Exception as e:
            result = {"success": False, "gallery_id": None, "comments": 0, "error": str(e)}
        sleep_with_jitter()
        return index, url, result

    with flush_on_ban(data_buffer), worker_output():
        if workers == 1:
            for index, url in enumerate(urls, start=1):
                print(f"\n{label} [{index}/{total}]: {url}")
                _, _, result = crawl_one(index, url)
                print_single_gallery_result(result)
        else:
            print(f"Crawling {total} gallery/galleries with {workers} parallel workers.")
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gallery") as executor:
                futures = [
                    executor.submit(crawl_one, index, url)
                    for index, url in active_urls(urls)
                ]
                for future in as_completed(futures):
                    try:
                        index, url, result = future.result()
                    except TemporaryIPBan:
                        for pending in futures:
                            pending.cancel()
                        raise
                    print(f"\n{label} [{index}/{total}]: {url}")
                    print_single_gallery_result(result)

    data_buffer.flush()

    stats = deletion_tracker.get_stats() if deletion_tracker is not None else None
    if stats is not None:
        print(f"Deletion check stats: {json.dumps(stats, ensure_ascii=False)}")
    return stats
