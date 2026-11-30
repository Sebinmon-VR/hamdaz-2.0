"""The check-in page the Teams link opens.

Served from this API's own address, not the frontend's, on purpose. The ERP's
frontend and API are on two different Azure domains, so the frontend's calls
carry the sign-in cookie as a *third-party* cookie, and iPhones (Safari, and
every iOS browser and in-app browser, which are all Safari underneath) refuse
those. Staff check in from their phones, many of them iPhones. Here the page
and the calls it makes share one address, so the cookie is first-party and
sign-in sticks.

Sign-in is the ERP's usual Microsoft sign-in; it comes back here afterwards
(``auth.router`` returns to an ``/attendance/`` path on the API when asked).
That sign-in also remembers the phone (``passes``), so the following days'
links open straight to Check in.

The page asks the phone for its location only when Check in or Check out is
tapped, takes the best reading it gets within a few seconds, and sends it.
"""

from __future__ import annotations

import html
import secrets
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance import passes
from app.attendance.router import DEVICE_COOKIE
from app.attendance.service import utcnow
from app.auth.deps import current_user
from app.core.config import Settings, get_settings
from app.core.db import get_session

router = APIRouter(tags=["attendance"])

#: The page's own path under the API prefix; the sign-in comes back to it.
PAGE_PATH = "/attendance/check-in"
DEVICE_DAYS = 400


@router.get(PAGE_PATH, response_class=HTMLResponse, include_in_schema=False)
async def check_in_page(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    here = f"{settings.api_prefix}{PAGE_PATH}"
    now = utcnow()
    device = request.cookies.get(DEVICE_COOKIE) or secrets.token_urlsafe(18)
    held = request.cookies.get(passes.PASS_COOKIE)
    found = await passes.check(session, held, now=now, days=settings.attendance_remember_days)
    try:
        user = await current_user(request, session, settings)
    except HTTPException:
        # No ERP sign-in (it lasts a working day): a remembered phone will do.
        if found is None:
            return RedirectResponse(f"{settings.api_prefix}/auth/login?next={quote(here)}",
                                    status_code=303)
        user = found[0]
    # Signed in here, so remember this phone: tomorrow's link opens straight
    # to Check in. A pass for somebody else (a shared phone) is replaced.
    token = held if found is not None and found[0].id == user.id else await passes.issue(
        session, user=user, device=device, user_agent=request.headers.get("user-agent"), now=now)

    first = (user.display_name or "").split(" ")[0] or "there"
    body = (PAGE.replace("{{API}}", settings.api_prefix)
            .replace("{{NAME}}", html.escape(first))
            .replace("{{DAYS}}", str(settings.attendance_remember_days)))
    response = HTMLResponse(body, headers={"Cache-Control": "no-store",
                                           "Referrer-Policy": "no-referrer"})
    if not request.cookies.get(DEVICE_COOKIE):
        response.set_cookie(DEVICE_COOKIE, device,
                            max_age=DEVICE_DAYS * 86400, httponly=True,
                            secure=settings.cookie_secure, samesite="lax", path="/")
    # Set on every visit, so its 30 days (or whatever is set) run from today.
    passes.set_cookie(response, token, settings)  # type: ignore[arg-type]
    return response


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>Attendance · Hamdaz</title>
<style>
:root{--bg:#f4f5f7;--panel:#fff;--ink:#111827;--ink2:#374151;--ink3:#6b7280;--line:#e5e7eb;
--accent:#0f766e;--on-accent:#fff;--good:#047857;--warn:#a16207;--bad:#b91c1c;
--good-soft:#ecfdf5;--warn-soft:#fefce8;--bad-soft:#fef2f2}
@media (prefers-color-scheme:dark){:root{--bg:#0b0f14;--panel:#111821;--ink:#e5e7eb;--ink2:#cbd5e1;
--ink3:#94a3b8;--line:#1f2a37;--accent:#2dd4bf;--on-accent:#042f2c;--good:#34d399;--warn:#facc15;
--bad:#f87171;--good-soft:#052e22;--warn-soft:#2a2305;--bad-soft:#2d0a0a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
-webkit-text-size-adjust:100%}
main{max-width:560px;margin:0 auto;background:var(--panel);min-height:100vh;
border-left:1px solid var(--line);border-right:1px solid var(--line)}
header{padding:18px 16px 14px;border-bottom:1px solid var(--line)}
.eyebrow{font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--ink3)}
h1{margin:2px 0 0;font-size:21px;font-weight:650}
.sub{color:var(--ink3);font-size:13px;margin-top:2px}
section{padding:16px;border-bottom:1px solid var(--line)}
.row{display:flex;justify-content:space-between;gap:12px;align-items:baseline}
.place{font-weight:600;font-size:16px}
.times{color:var(--ink2);font-size:13px;white-space:nowrap}
.line{margin-top:6px;font-size:14px;color:var(--ink2)}
.tag{display:inline-block;margin-left:6px;padding:0 7px;border-radius:4px;font-size:12px;
font-weight:600;line-height:20px}
.t-good{background:var(--good-soft);color:var(--good)}
.t-warn{background:var(--warn-soft);color:var(--warn)}
.t-bad{background:var(--bad-soft);color:var(--bad)}
.t-plain{background:var(--bg);color:var(--ink3)}
button.go{display:block;width:100%;margin-top:14px;height:52px;border:0;border-radius:8px;
background:var(--accent);color:var(--on-accent);font:inherit;font-size:17px;font-weight:650;
cursor:pointer}
button.go.out{background:var(--panel);color:var(--accent);border:1.5px solid var(--accent)}
button.go:disabled{opacity:.55}
input.note{width:100%;margin-top:10px;height:38px;border:1px solid var(--line);border-radius:6px;
padding:0 10px;font:inherit;font-size:14px;background:var(--panel);color:var(--ink)}
.msg{margin-top:12px;padding:9px 12px;border-left:3px solid;font-size:14px;line-height:1.4}
.m-good{border-color:var(--good);background:var(--good-soft)}
.m-warn{border-color:var(--warn);background:var(--warn-soft)}
.m-bad{border-color:var(--bad);background:var(--bad-soft)}
.empty{padding:28px 16px;color:var(--ink3);text-align:center}
h2{margin:0;padding:14px 16px 8px;font-size:12px;letter-spacing:.05em;text-transform:uppercase;
color:var(--ink3);font-weight:600}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:7px 16px;border-top:1px solid var(--line);text-align:left;vertical-align:top}
th{font-size:11px;color:var(--ink3);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
td.n{white-space:nowrap}
.foot{padding:14px 16px 28px;color:var(--ink3);font-size:12px;line-height:1.5}
</style>
</head>
<body>
<main>
<header>
<div class="eyebrow">Hamdaz · Attendance</div>
<h1>Hi {{NAME}}</h1>
<div class="sub" id="today"></div>
</header>
<div id="plans"><div class="empty">Loading…</div></div>
<div id="recent"></div>
<div class="foot">Your location is read once, when you tap Check in or Check out, and kept
with that mark for your manager. The time is the server's, not your phone's.<br>
This phone stays signed in for attendance for {{DAYS}} days after each use.
<a href="" id="forget">Sign this phone out</a></div>
</main>
<script>
(function () {
  "use strict";
  var API = "{{API}}";
  var data = null;
  var notes = {};
  var messages = {};
  var busy = null;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c];
    });
  }
  function signIn() {
    location.href = API + "/auth/login?next=" + encodeURIComponent(API + "/attendance/check-in");
  }
  function dayLabel(iso) {
    var d = new Date(iso + "T12:00:00");
    return d.toLocaleDateString(undefined, {weekday: "short", day: "numeric", month: "short"});
  }
  var TONE = {on_time: "t-good", late: "t-warn", not_in: "t-bad", absent: "t-bad",
              due: "t-warn", leave: "t-plain", holiday: "t-plain", upcoming: "t-plain",
              excused: "t-plain"};

  function load() {
    return fetch(API + "/attendance/my", {credentials: "same-origin",
                                           headers: {Accept: "application/json"}})
      .then(function (r) {
        if (r.status === 401) { signIn(); throw new Error("signed out"); }
        if (!r.ok) throw new Error("The attendance page couldn't load (" + r.status + ").");
        return r.json();
      })
      .then(function (d) { data = d; render(); })
      .catch(function (e) {
        if (e.message === "signed out") return;
        document.getElementById("plans").innerHTML =
          '<div class="empty">' + esc(e.message) + ' <a href="">Try again</a></div>';
      });
  }

  function markLine(m, word) {
    if (m.source === "manager") {
      return word + " " + esc(m.at_label) + " · added by " + esc(m.added_by_name || "your manager");
    }
    var where = m.inside ? "at the workplace" : m.distance_label + " away";
    var out = word + " " + esc(m.at_label) + " · " + esc(where);
    if (!m.inside) out += '<span class="tag t-warn">Outside</span>';
    return out;
  }

  function plan(row) {
    var id = row.schedule_id;
    var h = '<section><div class="row"><div class="place">' + esc(row.site_name) +
            '</div><div class="times">' + esc(row.times_label) + "</div></div>";
    var canIn = !row.check_in && ["holiday", "leave", "absent", "excused"]
                .indexOf(row.status) < 0;
    var canOut = row.check_in && !row.check_out;
    if (row.excuse && !row.check_in) {
      h += '<div class="line">Excused by your manager: ' + esc(row.excuse.reason) + "</div>";
    } else if (row.holiday) h += '<div class="line">Holiday: ' + esc(row.holiday) + "</div>";
    else if (row.leave === "whole") h += '<div class="line">You\'re on leave today.</div>';
    else if (row.leave) h += '<div class="line">Half day leave (' + esc(row.leave) + ").</div>";
    if (row.check_in) {
      h += '<div class="line">' + markLine(row.check_in, "Checked in");
      if (row.status === "late") {
        h += '<span class="tag t-warn">' + row.late_minutes + " min late</span>";
      }
      h += "</div>";
    } else if (!row.holiday && row.leave !== "whole" && !row.excuse) {
      var starts = row.times_label.split(" – ")[0];
      h += '<div class="line">' + esc(row.status_label) + '<span class="tag ' +
           (TONE[row.status] || "t-plain") + '">starts ' + esc(starts) + "</span></div>";
    }
    if (row.check_out) {
      h += '<div class="line">' + markLine(row.check_out, "Checked out") + "</div>";
    }
    if (canIn || canOut) {
      var kind = canIn ? "in" : "out";
      var label = busy === id + kind ? "Getting your location…"
                                     : (canIn ? "Check in" : "Check out");
      h += '<input class="note" maxlength="300" placeholder="Note for your manager (optional)" ' +
           'data-note="' + esc(id) + '" value="' + esc(notes[id] || "") + '">';
      h += '<button class="go' + (canIn ? "" : " out") + '" data-id="' + esc(id) +
           '" data-kind="' + kind + '"' + (busy ? " disabled" : "") + ">" + label + "</button>";
    }
    var msg = messages[id];
    if (msg) h += '<div class="msg m-' + msg.tone + '">' + msg.html + "</div>";
    return h + "</section>";
  }

  function render() {
    document.getElementById("today").textContent =
      new Date().toLocaleDateString(undefined, {weekday: "long", day: "numeric", month: "long"});
    var plans = document.getElementById("plans");
    if (!data.today.length) {
      plans.innerHTML = '<div class="empty">You\'re not on the attendance schedule today.</div>';
    } else {
      plans.innerHTML = data.today.map(plan).join("");
    }
    var recent = document.getElementById("recent");
    if (!data.recent.length) { recent.innerHTML = ""; return; }
    recent.innerHTML = "<h2>Last two weeks</h2><table><thead><tr><th>Day</th><th>Place</th>" +
      "<th>In</th><th>Out</th></tr></thead><tbody>" + data.recent.map(function (r) {
        var status = r.check_in ? (r.status === "late" ? r.late_minutes + " min late" : "")
                                : r.status_label;
        return "<tr><td class=n>" + esc(dayLabel(r.day)) + "</td><td>" + esc(r.site_name) +
          "</td><td class=n>" + (r.check_in ? esc(r.check_in.at_label) : "—") +
          (status ? '<br><span class="tag ' + (TONE[r.status] || "t-plain") +
                    '" style="margin:2px 0 0">' + esc(status) + "</span>" : "") +
          "</td><td class=n>" + (r.check_out ? esc(r.check_out.at_label) : "—") + "</td></tr>";
      }).join("") + "</tbody></table>";
  }

  function locate() {
    return new Promise(function (resolve, reject) {
      if (!("geolocation" in navigator)) { reject({code: 0}); return; }
      if (window.isSecureContext === false) { reject({code: 9}); return; }
      var best = null, done = false, watch = null, soft = null, hard = null;
      function stop() {
        done = true;
        if (watch !== null) navigator.geolocation.clearWatch(watch);
        clearTimeout(soft); clearTimeout(hard);
      }
      function finish() {
        if (done) return;
        stop();
        if (best) resolve(best); else reject({code: 3});
      }
      watch = navigator.geolocation.watchPosition(function (p) {
        if (!best || p.coords.accuracy < best.coords.accuracy) best = p;
        if (best.coords.accuracy <= 40) finish();
      }, function (e) {
        if (done) return;
        if (e.code === 1) { stop(); reject(e); } else if (best) finish();
      }, {enableHighAccuracy: true, maximumAge: 0, timeout: 20000});
      soft = setTimeout(function () { if (best) finish(); }, 8000);
      hard = setTimeout(finish, 25000);
    });
  }

  var WHY = {
    0: "This browser can't give a location. Open the link in Safari or Chrome.",
    1: "Location is blocked for this page. Allow it (iPhone: Settings → Privacy → Location " +
       "Services → Safari Websites → While Using; Android: tap the lock icon by the address → " +
       "Permissions → Location), then tap again. If you opened this inside Teams, open it in " +
       "Safari or Chrome instead.",
    2: "Your phone couldn't work out where it is. Turn on Location, step near a window or " +
       "outside, and tap again.",
    3: "Getting your location took too long. Turn on Location (and Wi-Fi helps), then tap again.",
    9: "This page needs a secure (https) address to read your location."
  };

  function mark(id, kind) {
    busy = id + kind; messages[id] = null; render();
    locate().then(function (p) {
      return fetch(API + "/attendance/my/marks", {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json", Accept: "application/json"},
        body: JSON.stringify({schedule_id: id, kind: kind, latitude: p.coords.latitude,
          longitude: p.coords.longitude,
          accuracy_m: Math.round(p.coords.accuracy * 10) / 10,
          note: (notes[id] || "").trim() || null})
      }).then(function (r) {
        if (r.status === 401) { signIn(); throw {silent: true}; }
        return r.json().then(function (body) { return {ok: r.ok, body: body}; });
      }).then(function (res) {
        if (!res.ok) {
          var d = res.body && res.body.detail;
          throw {text: typeof d === "string" ? d : "That didn't go through. Tap again."};
        }
        var row = res.body.row;
        var outside = row && (kind === "in" ? row.check_in : row.check_out);
        messages[id] = {tone: outside && !outside.inside ? "warn" : "good",
                        html: esc(res.body.message)};
        notes[id] = "";
        return load();
      });
    }).catch(function (e) {
      if (e && e.silent) return;
      var text = e && e.text ? e.text : (e && e.code in WHY ? WHY[e.code] : WHY[2]);
      messages[id] = {tone: "bad", html: esc(text)};
    }).then(function () { busy = null; render(); });
  }

  document.addEventListener("click", function (ev) {
    var b = ev.target.closest && ev.target.closest("button.go");
    if (b && !busy) mark(b.getAttribute("data-id"), b.getAttribute("data-kind"));
  });
  document.getElementById("forget").addEventListener("click", function (ev) {
    ev.preventDefault();
    var ask = "Sign this phone out of attendance? The next link will ask you to sign in.";
    if (!confirm(ask)) return;
    fetch(API + "/attendance/my/forget-phone", {method: "POST", credentials: "same-origin"})
      .then(function () {
        document.getElementById("plans").innerHTML =
          '<div class="empty">This phone is signed out of attendance.</div>';
        document.getElementById("recent").innerHTML = "";
      });
  });
  document.addEventListener("input", function (ev) {
    var id = ev.target.getAttribute && ev.target.getAttribute("data-note");
    if (id) notes[id] = ev.target.value;
  });
  load();
})();
</script>
</body>
</html>
"""
