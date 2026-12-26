"""Server-side rendering for the Dustbake work surface.

Pure presentation: render_page(snapshot) returns the full HTML page and
render_jobs_fragment(snapshot) returns the summary + job cards.  The data comes
from JobStore.view_snapshot() (the same snapshot /api/reviews reads), so the
page and the JSON API cannot disagree.  The shell/CSS/JS live in index.html
(loaded as a template; HTML is emitted here, never built by the browser).
"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path
from urllib.parse import quote

_TEMPLATE_PATH = Path(__file__).resolve().parent / "index.html"
_TEMPLATE_CACHE = {"key": None, "value": ""}

STATE_TEXT = {
    "needs_work": "needs pipeline/prompt/source work",
    "re_running": "re-running",
    "updated": "updated / succeeded",
    "generated_unverified": "succeeded · awaiting review",
    "achieved": "achieved",
    "superseded": "superseded",
    "received": "received",
    "running": "running",
}

VIEW_RE = re.compile(r"^view_\d{3}\.png$", re.I)
THUMB_RE = re.compile(r"^thumb_\d{3}\.jpg$", re.I)


def template_key():
    """Identity of the shell file; lets callers invalidate rendered bytes when the
    template changes without a service restart (web/index.html is read per render)."""
    try:
        st = _TEMPLATE_PATH.stat()
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def _template() -> str:
    key = template_key()
    if not _TEMPLATE_CACHE["value"] or _TEMPLATE_CACHE["key"] != key:
        _TEMPLATE_CACHE["value"] = _TEMPLATE_PATH.read_text(encoding="utf-8")
        _TEMPLATE_CACHE["key"] = key
    return _TEMPLATE_CACHE["value"]


def esc(value) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _file_url(job_id, name) -> str:
    return "/api/jobs/%s/files/%s" % (quote(str(job_id), safe=""), quote(str(name), safe=""))


def fmt_postflight(job: dict) -> str:
    pf = job.get("postflight")
    if pf is None:
        return "postflight: null"
    if not isinstance(pf, dict):
        return "postflight: %s" % pf
    panels = pf.get("panels")
    rows = panels if (panels and len(panels)) else (pf.get("views") or [])

    def iou_text(value):
        if value is None:
            return "—"
        try:
            return "%.3f" % float(value)
        except (TypeError, ValueError):
            return "—"

    ious = " / ".join(iou_text((row or {}).get("iou")) for row in rows)
    failures = pf.get("failures") or []
    text = "postflight: %s · IoUs %s · failures %d" % (
        "ok" if pf.get("ok") else "failed", ious or "—", len(failures))
    if failures:
        text += " (" + "; ".join(str(f) for f in failures) + ")"
    return text


def _render_card(job: dict, shadow_first: set, reasons: list) -> str:
    job_id = str(job.get("id") or "")
    status = job.get("status")
    req = job.get("request") or {}
    req_state = req.get("state") or status
    files = job.get("files") or []
    parts = []
    parts.append('<article class="job" id="job-%s" data-job="%s">' % (esc(job_id), esc(job_id)))

    v_total = int(job.get("versions_total") or 1)
    v_num = int(job.get("version") or 1)
    head = ['<div class="job-head">',
            '<strong>%s</strong>' % esc(job_id),
            '<span>%s</span>' % esc(job.get("filename")),
            '<span class="badge">%s</span>' % esc(STATE_TEXT.get(req_state, req_state)),
            '<span class="badge">run: %s</span>' % esc(status)]
    if v_total > 1:
        head.append('<span class="badge version" title="version %d of %d of this request">V%d <small>of %d</small></span>'
                    % (v_num, v_total, v_num, v_total))
    if job_id in shadow_first:
        head.append('<span class="badge shadow">shadow candidate</span>')
    if job.get("control"):
        head.append('<span class="badge">control: %s</span>' % esc(job.get("control")))
    head.append("</div>")
    parts.append("".join(head))

    parts.append('<p class="prompt">Prompt / description: %s</p>' % esc(job.get("description")))

    meta = "%s views · atlas %s · created %s" % (
        esc(job.get("views")), esc(job.get("atlas")), esc(job.get("created_at")))
    if job.get("seed") is not None:
        meta += " · seed %s%s" % (esc(job.get("seed")), " (pinned)" if job.get("seed_pinned") else "")
    if job.get("seed_requested") is not None:
        meta += " · seed_requested %s" % esc(job.get("seed_requested"))
    if job.get("views_forced"):
        meta += " · forced hero shots %s" % esc(", ".join(str(v) for v in job.get("views_forced")))
    parts.append('<p class="meta">%s</p>' % meta)
    parts.append('<p class="meta">%s</p>' % esc(fmt_postflight(job)))

    if v_total > 1:
        req_line = "request: %s · version V%d of %d" % (esc(req_state), v_num, v_total)
    else:
        req_line = "request: %s" % esc(req_state)
    if req.get("reason"):
        req_line += " — %s" % esc(req.get("reason"))
    if job.get("successor"):
        req_line += " · successor %s" % esc(job.get("successor"))
    parts.append('<p class="meta">%s</p>' % req_line)
    version_ids = job.get("version_ids") or []
    if v_total > 1 and len(version_ids) > 1:
        chips = []
        for i, vid in enumerate(version_ids, 1):
            if vid == job_id:
                chips.append('<a class="current" href="#job-%s">V%d</a>' % (esc(vid), i))
            else:
                chips.append('<a href="#job-%s">V%d</a>' % (esc(vid), i))
        parts.append('<p class="meta versions-line">versions: %s</p>' % " · ".join(chips))
    if job.get("successor"):
        parts.append('<p class="meta"><a href="#job-%s">new attempt / successor: %s ↗</a></p>'
                     % (esc(job.get("successor")), esc(job.get("successor"))))

    grade = job.get("grade") or {}
    if grade.get("graded"):
        parts.append('<p class="meta">graded at %s</p>' % esc(grade.get("graded_at") or "—"))
    else:
        parts.append('<p class="meta">not graded</p>')

    sources = [name for name in ("moss.png", "depth.png") if name in files]
    if sources:
        figs = []
        for name in sources:
            caption = ("moss.png — generated sheet (MOSS output)" if name == "moss.png"
                       else "depth.png — depth input")
            figs.append('<figure><img loading="lazy" alt="%s — %s" src="%s"><figcaption>%s</figcaption></figure>'
                        % (esc(job_id), esc(name), esc(_file_url(job_id, name)), esc(caption)))
        parts.append('<div class="sources">%s</div>' % "".join(figs))

    views = sorted(name for name in files if VIEW_RE.match(name))[:4]
    shots = views or sorted(name for name in files if THUMB_RE.match(name))[:4]
    grid = []
    for name in shots:
        label = re.sub(r"\.[^.]+$", "", name)
        grid.append('<figure><img loading="lazy" alt="%s — %s" src="%s"><figcaption>%s</figcaption></figure>'
                    % (esc(job_id), esc(name), esc(_file_url(job_id, name)), esc(label)))
    parts.append('<div class="views">%s</div>' % "".join(grid))

    moss_prompt = job.get("moss_prompt")
    summary_text = ("MOSS prompt + NEG (verbatim)" if moss_prompt is not None
                    else "MOSS prompt not recorded (pre-addendum job)")
    moss = ['<details class="moss-params"><summary>%s</summary>' % esc(summary_text)]
    if moss_prompt is not None:
        moss.append('<div>MOSS prompt sent:</div><pre>%s</pre>' % esc(moss_prompt))
    if job.get("moss_neg") is not None:
        moss.append('<div>NEG:</div><pre>%s</pre>' % esc(job.get("moss_neg")))
    if job.get("moss_source") or job.get("moss_generator"):
        pointers = json.dumps({
            "source": job.get("moss_source") or None,
            "generator": job.get("moss_generator") or None,
            "seed": job.get("seed") if job.get("seed") is not None else None,
            "seed_pinned": job.get("seed_pinned") is True,
        }, indent=1)
        moss.append('<div>Generator / pointers:</div><pre>%s</pre>' % esc(pointers))
    moss.append("</details>")
    parts.append("".join(moss))

    links = ['<p class="meta">',
             '<a href="/viewer.html?id=%s" target="_blank" rel="noopener">open in 3D viewer ↗</a>'
             % esc(quote(job_id, safe="")),
             ' · <a href="/api/jobs/%s">job API</a>' % esc(quote(job_id, safe=""))]
    if "spin.gif" in files:
        links.append(' · <a href="%s" target="_blank" rel="noopener">spin.gif</a>'
                     % esc(_file_url(job_id, "spin.gif")))
    if grade.get("graded"):
        links.append(' · <a href="%s">grade record</a>'
                     % esc(grade.get("url") or "/api/jobs/%s/grade" % job_id))
    links.append("</p>")
    parts.append("".join(links))

    if files:
        ordered = sorted(files, key=lambda name: (0 if str(name).endswith(".glb") else 1, str(name)))
        links_html = " · ".join('<a href="%s">%s</a>' % (esc(_file_url(job_id, name)), esc(name))
                                for name in ordered)
        parts.append('<p class="meta files"><span>files: </span>%s</p>' % links_html)

    review = job.get("review")
    if review:
        last = "last review: %s by %s at %s" % (
            esc(review.get("rating")), esc(review.get("by") or "—"), esc(review.get("at")))
        if review.get("reason"):
            last += " — %s" % esc(review.get("reason"))
        if review.get("corrections"):
            last += " · corrections: %s" % esc(review.get("corrections"))
        if (review.get("count") or 0) > 1:
            last += " (%s reviews)" % esc(review.get("count"))
        parts.append('<p class="last">%s</p>' % last)

    if status in ("succeeded", "failed"):
        reason_options = ['<option value="">Choose a reason…</option>']
        for group in reasons or []:
            reason_label = "%s (%s)" % (group.get("reason"), group.get("count"))
            reason_options.append('<option value="%s">%s</option>'
                                  % (esc(group.get("reason")), esc(reason_label)))
        reason_options.append('<option value="__other__">Other…</option>')
        parts.append("".join([
            '<form class="review-form" data-job="%s" data-kind="review">' % esc(job_id),
            '<label for="rating-%s">Rating</label>' % esc(job_id),
            '<select id="rating-%s" name="rating"><option value="">Choose…</option>'
            '<option value="accept">accept</option><option value="reject">reject</option></select>' % esc(job_id),
            '<label for="reason-%s">Reason</label>' % esc(job_id),
            '<div><select id="reason-%s" name="reason">%s</select>'
            '<input id="reason-other-%s" name="reason_other" maxlength="1000" '
            'placeholder="type a new reason" hidden></div>' % (esc(job_id), "".join(reason_options), esc(job_id)),
            '<label for="corrections-%s">Corrections / notes</label>' % esc(job_id),
            '<textarea id="corrections-%s" name="corrections" maxlength="1000" '
            'placeholder="what should be corrected (optional)"></textarea>' % esc(job_id),
            '<label for="by-%s">By</label>' % esc(job_id),
            '<input id="by-%s" name="by" maxlength="80" placeholder="your name">' % esc(job_id),
            '<div class="actions"><button type="submit">Submit review</button>'
            '<span class="status-msg"></span></div>',
            '</form>',
        ]))

    if status == "succeeded":
        accepts = req.get("acceptance")
        if accepts:
            parts.append(
                '<p class="flag-line" style="border-left-color: var(--accent); color: var(--ink)">'
                '✔ accepted by %s — %s (%s)</p>'
                % (esc(accepts.get("reader")), esc(accepts.get("evidence")), esc(accepts.get("at"))))
        parts.append("".join([
            '<details class="accept-box">',
            '<summary>%s</summary>' % esc("Accept again" if accepts else "Accept this generation (reader token)"),
            '<form class="accept-form" data-job="%s" data-kind="accept">' % esc(job_id),
            '<input type="password" name="token" autocomplete="off" '
            'placeholder="Reader token (Authorization: Bearer …)" required>',
            '<textarea name="evidence" maxlength="2000" '
            'placeholder="What you read (the evidence: views, numbers, grader record)…" required></textarea>',
            '<button type="submit">Record acceptance</button>',
            '</form>',
            '</details>',
        ]))

    parts.append("</article>")
    return "\n".join(parts)


def _render_version_group(members: list, shadow_first: set, reasons: list) -> str:
    """One request card: the newest version first; earlier versions fold into a
    <details> strip so a rehash reads as V2 of V1, not as an unrelated job."""
    # newest (highest version) first regardless of queue order
    members = sorted(members, key=lambda j: int(j.get("version") or 1), reverse=True)
    latest = members[0]
    out = [_render_card(latest, shadow_first, reasons)]
    older = members[1:]
    if older:
        labels = []
        for job in sorted(older, key=lambda j: int(j.get("version") or 1)):
            verdict = (job.get("review") or {}).get("rating") or job.get("status") or "?"
            labels.append("V%s %s" % (job.get("version") or 1, verdict))
        body = "\n".join(_render_card(job, shadow_first, reasons) for job in older)
        out.append('<details class="versions"><summary>%s</summary>\n%s\n</details>'
                   % (esc("Earlier versions (%d): %s" % (len(older), " · ".join(labels))), body))
    return "\n".join(out)


def render_jobs_fragment(snapshot: dict) -> str:
    """The summary line + job cards (the #runs-fragment inner HTML).

    Cards are grouped by request lineage (version_root): the newest version shows first
    with a V{n} badge and a version strip; earlier versions of the same request fold into
    one collapsible 'Earlier versions' section under it."""
    queue = snapshot.get("queue") or []
    reasons = snapshot.get("reasons") or []
    shadow_first = set(snapshot.get("shadow_first") or [])
    reviews = snapshot.get("reviews") or []
    summary = "%d finished runs · newest first · %d shadow candidates · %d reviews recorded" % (
        len(queue), len(shadow_first), len(reviews))
    out = ['<p class="muted" id="summary">%s</p>' % esc(summary)]
    if not queue:
        out.append('<div id="jobs"><p class="muted">No finished runs yet.</p></div>')
    else:
        groups: list[list] = []
        index: dict[str, int] = {}
        for job in queue:
            root = str(job.get("version_root") or job.get("id") or "")
            if root not in index:
                index[root] = len(groups)
                groups.append([])
            groups[index[root]].append(job)
        cards = "\n".join(_render_version_group(g, shadow_first, reasons) for g in groups)
        out.append('<div id="jobs">\n%s\n</div>' % cards)
    return "\n".join(out)


def _render_service(health: dict) -> dict:
    jobs = health.get("jobs") or {}
    counts = " · ".join("%s %s" % (key, value) for key, value in jobs.items())
    return {
        "REPO_HEAD": esc(health.get("repo_head")),
        "BINARY": esc("present" if health.get("binary_present") else "missing"),
        "WORKER": esc("alive" if health.get("worker_alive") else "stopped"),
        "JOB_COUNTS": esc(counts),
        "MODE": esc("mock executor (no model)" if health.get("mock") else "real pipeline"),
    }


def render_page(snapshot: dict) -> str:
    """The full rendered work surface: shell + service values + jobs fragment."""
    values = _render_service(snapshot.get("health") or {})
    values["REVISION"] = esc(snapshot.get("revision", 0))
    page = _template()
    # Scalars first, fragment last: str.replace does not re-scan inserted text, so
    # placeholder-looking strings inside a job description are never expanded.
    for key, value in values.items():
        page = page.replace("{{" + key + "}}", value)
    page = page.replace("{{FRAGMENT}}", render_jobs_fragment(snapshot))
    return page
