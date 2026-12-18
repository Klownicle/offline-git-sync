"""Review public repository moves before changing a saved remote and local origin."""

from dataclasses import dataclass
import secrets
import time

import github_dashboard as dashboard
import github_forgejo as forgejo
import github_management as management
import github_origin as origin
import github_progress as progress
import github_refresh as refresh
from github_sources import Repository, parse_repository, remote_for


REVIEW_SECONDS = 900
_STALE = "The sync or its destination changed. Review the address again before approving it."


@dataclass(frozen=True)
class Review:
    created: float
    repository: str
    job: dict
    automatic: bool
    target: Repository
    remote_id: int
    default_branch: str
    checkout: dict


def _available(jobs, repository, target):
    for key, job in jobs.items():
        if key != repository and target.key.casefold() in {
                key.casefold(), remote_for(key, job).key.casefold()}:
            raise ValueError("That address already belongs to another sync, including archived syncs.")


def _verify(candidate):
    metadata = forgejo.verify_destination(candidate)
    target = Repository(candidate.host, *metadata["full_name"].split("/"))
    branch = metadata.get("default_branch")
    if metadata.get("empty") is True or not isinstance(branch, str) or not branch:
        raise ValueError("The destination does not report a usable default branch.")
    return target, metadata


def preview(reviews, repository, address):
    """Store sensitive checkout details only inside the current dashboard helper."""
    sync = management._sync()
    jobs = sync.load_config()
    job = management._job(jobs, repository)
    local = parse_repository(repository, allow_url=False)
    current = remote_for(repository, job)
    if not isinstance(address, str):
        raise ValueError("Enter a public HTTPS repository address or check for a redirect.")
    address = address.strip()
    if address:
        if not address.lower().startswith("https://"):
            raise ValueError("Enter a full public HTTPS repository address.")
        candidate = parse_repository(address)
    else:
        candidate = forgejo.discover_redirect(current)
    if candidate.key.casefold() == current.key.casefold():
        raise ValueError("This is already the current sync address.")
    _available(jobs, repository, candidate)
    target, metadata = _verify(candidate)
    checkout = origin.inspect_origin(sync, local, current, target)
    branch = job.get("branch") or checkout.get("branch")
    warning = ""
    if checkout["has_checkout"] and not checkout.get("branch"):
        raise ValueError("The checkout is detached. Restore its branch before changing the sync address.")
    if branch and branch != metadata["default_branch"]:
        warning = (f"The existing branch is {branch}. The new default is {metadata['default_branch']}. "
                   "This sync keeps its existing branch and will stop if that branch is missing.")
    now = time.monotonic()
    for token, review in list(reviews.items()):
        if now - review.created >= REVIEW_SECONDS or review.repository == repository:
            del reviews[token]
    while len(reviews) >= 16:
        del reviews[next(iter(reviews))]
    token = secrets.token_urlsafe(32)
    reviews[token] = Review(now, repository, job, not address, target, metadata["id"],
                            metadata["default_branch"], checkout)
    description = metadata.get("description")
    return {"repository": repository, "old_url": current.web_url, "new_url": target.web_url,
            "old_host": current.host, "new_host": target.host, "automatic": not address,
            "description": description[:1024] if isinstance(description, str) else "",
            "default_branch": metadata["default_branch"], "local_branch": branch,
            "branch_warning": warning, "source_folder": str(local.source_path(sync.BASE)),
            "release_folder": str(local.releases_path(sync.BASE)),
            "has_checkout": checkout["has_checkout"], "token": token, "expires_in": REVIEW_SECONDS}


def approve(reviews, repository, token):
    """Recheck the reviewed destination, then commit under the existing job locks."""
    review = reviews.get(token) if isinstance(token, str) else None
    if (not review or review.repository != repository
            or time.monotonic() - review.created >= REVIEW_SECONDS):
        raise ValueError("Review this address again. The approval is missing or expired.")
    local = parse_repository(repository, allow_url=False)
    current = remote_for(repository, review.job)
    if review.automatic:
        discovered = forgejo.discover_redirect(current)
        if discovered.key.casefold() != review.target.key.casefold():
            raise ValueError(_STALE)
    target, metadata = _verify(review.target)
    if (target != review.target or metadata["id"] != review.remote_id
            or metadata["default_branch"] != review.default_branch):
        raise ValueError(_STALE)
    with management._locked(repository) as sync:
        jobs = sync.load_config()
        job = management._job(jobs, repository)
        if job != review.job or time.monotonic() - review.created >= REVIEW_SECONDS:
            raise ValueError(_STALE)
        _available(jobs, repository, target)
        pending = refresh.progress_snapshot(sync.BASE, repository, progress.snapshot(sync.BASE, repository))
        if pending and pending.get("status") in {"queued", "running"}:
            raise ValueError("Wait for the pending sync or release refresh to finish before changing its address.")
        job.update(remote_repository=target.key, remote_id=review.remote_id, address_changed_at=dashboard.now())
        jobs[repository] = job
        sync.validate_jobs(jobs)
        with origin.change_origin(sync, local, current, target, review.checkout):
            management._write_config(sync, jobs)
        del reviews[token]
        result = {"repository": repository, "remote_repository": target.key, "new_url": target.web_url}
        try:
            dashboard.cache_remote_description(sync.BASE, repository, target, metadata)
        except OSError:
            result["warning"] = "The address was saved. The description will update on a future sync."
    management._render(sync)
    return result
