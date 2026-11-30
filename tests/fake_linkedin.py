"""A fake LinkedIn-style job page + Easy Apply dialog for offline tests (never touches linkedin.com). Fictional data only.

GET /job?kind=ok            job page, Easy Apply -> 4-step dialog (contact, resume, questions, review) -> Submit -> 'Application sent' dialog
GET /job?kind=essay         same, but the questions step has a required essay no rule can answer
GET /job?kind=stuck         after Submit the form stays, Submit is disabled and a notice says it could not confirm the send
GET /job?kind=external      only an external 'Apply' button with no href: it opens a new tab on the employer's (fake) ATS page /ext/acme/42
GET /job?kind=external_link only an external 'Apply' link through LinkedIn's externalApply redirect (?url=<employer ATS URL>)
GET /job?kind=applied       no button; the page says 'Applied 3 days ago'
GET /job?kind=long          6 steps: contact, resume, a step with NO questions, questions, more questions, review
GET /job?kind=saved         the resume step lists two saved resumes (one named like ours, preselected); an upload adds a new entry and selects it
GET /job?kind=saved_sticky  same, but LinkedIn keeps the old saved resume selected after the upload
GET /job?kind=saved_only    the resume step lists saved resumes only (no upload box)
GET /job?kind=swap          the page swaps the uploaded file for a different PDF of the same name (the box no longer holds the approved file)
GET /job?kind=prefill       LinkedIn pre-filled screening answers it remembered (sponsorship 'No', a custom required text)
GET /job?kind=imm_ambiguous the questions step adds an ambiguous immigration wording ('Will you require sponsorship?')
GET /job?kind=cover         the resume step also has a REQUIRED cover-letter upload
GET /job?kind=cover_text    the questions step has a REQUIRED cover-letter text box
GET /job?kind=invalid       the phone number is flagged aria-invalid with an inline error
GET /job?kind=reviewerr     the review page shows an inline error for a missing required answer
GET /job?kind=already       after Submit the dialog says the job was already applied to
GET /job?kind=toast         after Submit the dialog closes and only a page banner (no dialog) says 'Application sent'
GET /job?kind=page_status   after Submit the dialog closes and the job page's 'Application status' card says 'Application submitted · now' (live 2026-11-29)
GET /job?kind=page_status_old  same card, but timed '3 days ago' (an older application, not this click)
GET /job?kind=post_checkpoint after Submit the page goes to /checkpoint/challenge
GET /job?kind=native_city   native, plus a required Location (city) typeahead (aria-autocomplete="list", aria-owns listbox) that must be picked
GET /job?kind=native_city_prefill  native_city, but LinkedIn already filled the city from the member profile
GET /job?kind=native_upload_button  native; the resume step has saved resumes and an 'Upload resume' button that creates the file box on click
GET /job?kind=native_slow   native, but the dialog is only a spinner for 2.5 s before the first step renders
GET /job?kind=native_work   native + a work-experience step LinkedIn pre-filled with a job that IS in the fictional profile
GET /job?kind=native_work_other  same, but the pre-filled employer is not in the profile
GET /job?kind=native_work_two  two entries: a job NOT in the profile (empty city) and the matching one
GET /job?kind=native_work_nocity  the matching entry with an empty City
GET /job?kind=native_work_tutor_nocity  a matching entry (by patterns) with an empty City and no city for it in employment_history.jobs
GET /job?kind=native_edu    an empty education entry (school, From/To month+year, degree, field of study) to fill from the profile
GET /job?kind=native_edu_other  an education entry LinkedIn pre-filled with a school that is not in the profile
GET /job?kind=native_edu_cc  an entry for the profile's SECOND school (its own degree and dates, never the primary's)
GET /job?kind=native        same as ok, but LinkedIn's late-2026 markup: a native <dialog open data-testid="dialog"> with hashed classes and no role
GET /job?kind=captcha_modal the second step shows a visible CAPTCHA widget inside the dialog
GET /job?kind=mfa           200 page asking for a two-step verification code
GET /job?kind=checkpoint    redirects to /checkpoint/challenge ('unusual activity')
GET /job?kind=unusual       200 page whose heading is a security check
GET /job?kind=login         redirects to /login
GET /ext/...                the employer's fake ATS page (what an external Apply hands off to)
POST /submit                records the multipart application body in SUBMISSIONS
"""
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

SUBMISSIONS: list[bytes] = []
HITS: list[str] = []

PAGE = """<html><head><title>Software Engineer | Acme | LinkedIn</title></head><body><h1>Software Engineer</h1><h2>Acme</h2>
%(apply)s
<div id="host"></div>
<div id="banner"></div>
<script>
const KIND = "%(kind)s";
const state = {};
const visited = [];
const SAVED = [{v: "r1", name: "Data Analyst.pdf"}, {v: "r2", name: "resume.pdf"}];   // r2 shares our file name: another job's resume
let savedSel = "r2";
const savedList = () => KIND === "native_upload_button"
  // LinkedIn late 2026: no value attribute (every radio reads 'on'), the file name only in aria-label, an empty <label for>
  ? SAVED.map(s => `<div><label for="sr_${s.v}"></label><input type="radio" id="sr_${s.v}" name="saved_resume" aria-label="${s.name}" ${s.v === savedSel ? "checked" : ""}></div>`).join("")
  : SAVED.map(s => `<label><input type="radio" name="saved_resume" value="${s.v}" ${s.v === savedSel ? "checked" : ""}> ${s.name}</label>`).join("");
const CONTACT = `<h3>Contact info</h3>
  <label for="em">Email address</label><select id="em" name="email" required><option>Select an option</option><option selected>alex@example.com</option></select>
  <label for="cc">Phone country code</label><select id="cc" name="cc" required><option>Select an option</option><option selected>United States (+1)</option></select>
  <label for="ph">Mobile phone number</label><input id="ph" name="phone" required value="5550100100">
  ${KIND.startsWith("native_city") ? '<label for="loc">Location (city)*</label><input id="loc" name="city" required data-testid="typeahead-input" aria-autocomplete="list" autocomplete="off" placeholder="Enter city or location"><div id="locbox"></div>' : ''}`;
const CITIES = ["Riverton Metropolitan Area", "Riverton, Illinois, United States", "Riverton, Wyoming, United States", "Riverton, Utah, United States"];
const RESUME = () => {
  if (KIND === "native_upload_button") {        // LinkedIn late 2026: saved resumes + an 'Upload resume' button; no file box until it is clicked
    return `<h3>Resume</h3><button type="button" id="upbtn">Upload resume</button><div id="saved">${savedList()}</div>`;
  }
  const saved = KIND.startsWith("saved") ? `<div id="saved">${savedList()}</div>` : "";
  const upload = KIND === "saved_only" ? "" : `<label for="rs">Upload resume</label><input id="rs" name="resume" type="file" ${KIND.startsWith("saved") ? "" : "required"}>`;
  const cover = KIND === "cover" ? '<label for="cl">Upload cover letter</label><input id="cl" name="cover" type="file" required>' : "";
  return `<h3>Resume</h3>${saved}${upload}${cover}`;
};
const QUESTIONS = () => {
  const pre = KIND === "prefill";
  return `<h3>Additional questions</h3>
  <fieldset><legend>Will you now or in the future require sponsorship for employment visa status? *</legend>
   <label><input type="radio" name="spons" value="Yes" required> Yes</label><label><input type="radio" name="spons" value="No" ${pre ? "checked" : ""}> No</label></fieldset>
  <label for="auth">Are you legally authorized to work in the United States? *</label>
  <select id="auth" name="auth" required><option>Select an option</option><option>Yes</option><option>No</option></select>
  ${KIND === "essay" ? '<label for="why">Why do you want to work at Acme? *</label><textarea id="why" name="why" required></textarea>' : ''}
  ${KIND === "imm_ambiguous" ? '<label for="amb">Will you require sponsorship? *</label><select id="amb" name="amb" required><option>Select an option</option><option>Yes</option><option>No</option></select>' : ''}
  ${KIND === "cover_text" ? '<label for="clt">Cover letter *</label><textarea id="clt" name="clt" required></textarea>' : ''}
  ${pre ? '<label for="fav">What is your favourite Acme product? *</label><input id="fav" name="fav" required value="Acme Rockets">' : ''}`;
};
const NOQ = `<h3>Work experience</h3><p>We pulled this from your profile. Nothing to answer here.</p>`;
const ENTRY = (i, e) => `<div class="entry" style="border:1px solid #ccc;margin:4px;padding:4px">
  <label for="wt${i}">Your title*</label><input id="wt${i}" name="work_title_${i}" required value="${e.title}">
  <label for="wc${i}">Company*</label><input id="wc${i}" name="work_company_${i}" required value="${e.company}">
  <select id="wm${i}" name="work_month_${i}"><option>Month</option><option selected>January</option><option>February</option></select>
  <label for="wcity${i}">City*</label><input id="wcity${i}" name="work_city_${i}" required value="${e.city}">
  <label for="wd${i}">Description*</label><textarea id="wd${i}" name="work_desc_${i}" required>${e.desc}</textarea></div>`;
const WORK = (entries) => `<h3>Work experience</h3>` + entries.map((e, i) => ENTRY(i, e)).join("");
const MONTHS = ["January","February","March","April","May","June","July","August","September","October","November","December"];
const YEARS = Array.from({length: 40}, (_, i) => String(2035 - i));
const SEL = (id, name, opts, req) => `<select id="${id}" name="${name}" ${req ? "required" : ""}><option>${name.includes("y") ? "Year" : "Month"}</option>${opts.map(o => `<option>${o}</option>`).join("")}</select>`;
const EDU = (school) => `<h3>Education</h3><div class="edu" style="border:1px solid #ccc;padding:4px">
  <label for="es">School*</label><input id="es" name="edu_school" required value="${school}">
  <p>From</p>${SEL("efm", "from_m", MONTHS, true)}${SEL("efy", "from_y", YEARS, true)}
  <label><input type="checkbox" name="edu_current"> I currently attend this institution</label>
  <p>To</p>${SEL("etm", "to_m", MONTHS, true)}${SEL("ety", "to_y", YEARS, true)}
  <label for="ed">Education Degree*</label><select id="ed" name="edu_degree" required><option>Select an option</option><option>Associate</option><option>Bachelor</option><option>Master</option></select>
  <label for="ef">Education Field of Study</label><select id="ef" name="edu_field"><option>Select an option</option><option>Computer Graphics</option><option>Computer Engineering</option><option>Computer Science</option></select></div>`;
const LAB = {title: "Computer Lab Assistant", company: "Example State University", city: "Lakeview", desc: "Helped students in the campus computer lab."};
const MORE = `<h3>A few more questions</h3><label for="rel">Are you willing to relocate? *</label>
  <select id="rel" name="relocate" required><option>Select an option</option><option>Yes</option><option>No</option></select>`;
const REVIEW = () => `<h3>Review your application</h3><p>Contact, resume and answers look good.</p>
  ${KIND === "reviewerr" ? '<div class="artdeco-inline-feedback--error">A required answer is missing: Notice period</div>' : ''}
  <input type="checkbox" id="follow-company-checkbox" name="follow" checked>
  <label for="follow-company-checkbox">Follow Acme to stay up to date with their page.</label>`;
const CAPTCHA = `<h3>Resume</h3><div class="g-recaptcha" style="width:304px;height:78px;border:1px solid #999">I'm not a robot</div>`;
const STEPS = KIND === "native_work" ? [CONTACT, RESUME, WORK([LAB]), QUESTIONS, REVIEW]
            : KIND === "native_work_other" ? [CONTACT, RESUME, WORK([{...LAB, company: "Unrelated Corp"}]), QUESTIONS, REVIEW]
            : KIND === "native_work_two" ? [CONTACT, RESUME, WORK([{title: "Software Engineer Intern", company: "Unrelated Corp", city: "", desc: "Wrote scripts."}, LAB]), QUESTIONS, REVIEW]
            : KIND === "native_work_nocity" ? [CONTACT, RESUME, WORK([{...LAB, city: ""}]), QUESTIONS, REVIEW]
            : KIND === "native_edu" ? [CONTACT, RESUME, EDU(""), QUESTIONS, REVIEW]
            : KIND === "native_edu_other" ? [CONTACT, RESUME, EDU("Lakeview Academy"), QUESTIONS, REVIEW]
            : KIND === "native_edu_cc" ? [CONTACT, RESUME, EDU("Riverton Community College"), QUESTIONS, REVIEW]
            : KIND === "native_work_tutor_nocity" ? [CONTACT, RESUME, WORK([{title: "Peer Tutor", company: "Example State University", city: "", desc: "Tutored first-year students."}]), QUESTIONS, REVIEW]
            : KIND === "long" ? [CONTACT, RESUME, NOQ, QUESTIONS, MORE, REVIEW]
            : KIND === "captcha_modal" ? [CONTACT, CAPTCHA, QUESTIONS, REVIEW]
            : [CONTACT, RESUME, QUESTIONS, REVIEW];
let step = 0;
function collect() {
  document.querySelectorAll("#body input, #body select, #body textarea").forEach(el => {
    if (el.type === "file") { if (el.files[0]) state[el.name] = el.files[0]; }
    else if (el.type === "checkbox") { if (el.checked) state[el.name] = "on"; else delete state[el.name]; }
    else if (el.type === "radio") { if (el.checked) state[el.name] = el.value === "on" ? el.id : el.value; }
    else state[el.name] = el.value;
  });
}
function valid() {
  let ok = true;
  document.querySelectorAll("#body [required]").forEach(el => {
    if (el.type === "radio") { if (![...document.querySelectorAll('#body [name="' + el.name + '"]')].some(r => r.checked)) ok = false; }
    else if (el.type === "file") { if (!el.files.length && !state[el.name]) ok = false; }
    else if (!el.value || /^Select an option/.test(el.value)) ok = false;
    else if (el.id === "loc" && el.dataset.picked !== "1") ok = false;          // typed text is not a location: one must be picked from the list
  });
  return ok;
}
function wireCity() {
  const loc = document.getElementById("loc"); if (!loc) return;
  if (KIND === "native_city_prefill" && !state.city) { state.city = "Riverton, Illinois, United States"; state.city_picked = "1"; loc.value = state.city; }
  loc.dataset.picked = state.city_picked || "";
  loc.addEventListener("input", () => {
    loc.dataset.picked = ""; delete state.city_picked;
    const q = loc.value.trim().toLowerCase(); const box = document.getElementById("locbox");
    if (q.length < 3) { box.innerHTML = ""; loc.removeAttribute("aria-owns"); return; }
    const hits = CITIES.filter(c => c.toLowerCase().includes(q));
    box.innerHTML = '<div role="listbox" id="locresults">' + hits.map((c, i) => `<div role="option" id="o${i}" aria-selected="false">${c}</div>`).join("") + "</div>";
    loc.setAttribute("aria-owns", "locresults");
    box.querySelectorAll('[role="option"]').forEach(o => o.addEventListener("click", () => {
      loc.value = o.innerText; loc.dataset.picked = "1"; state.city_picked = "1"; box.innerHTML = ""; loc.removeAttribute("aria-owns"); }));
  });
}
function wireUploadButton() {
  const b = document.getElementById("upbtn"); if (!b) return;
  b.onclick = () => {
    const inp = document.createElement("input"); inp.type = "file"; inp.style.display = "none"; document.body.appendChild(inp);
    inp.addEventListener("change", () => {
      const f = inp.files[0]; if (!f) return;
      state.resume = f; SAVED.unshift({v: "up", name: f.name}); savedSel = "up";
      document.getElementById("saved").innerHTML = savedList();
      setTimeout(() => inp.remove(), 300);          // LinkedIn replaces its file box shortly after the upload
    });
    inp.click();
  };
}
function wire() {
  wireCity();
  wireUploadButton();
  const rs = document.getElementById("rs");
  if (rs) rs.addEventListener("change", () => {
    const f = rs.files[0]; if (!f) return;
    if (KIND === "swap") {               // the page replaces the chosen file with a different one of the same name
      const dt = new DataTransfer(); dt.items.add(new File(["%%PDF-1.4 a different job's resume"], f.name, {type: "application/pdf"})); rs.files = dt.files;
    }
    if (KIND.startsWith("saved")) {
      SAVED.push({v: "r3", name: f.name});
      if (KIND !== "saved_sticky") savedSel = "r3";
      document.getElementById("saved").innerHTML = savedList();
    }
  });
  const ph = document.getElementById("ph");
  if (ph && KIND === "invalid") {
    ph.insertAdjacentHTML("afterend", '<div id="pherr" class="artdeco-inline-feedback--error"></div>');
    const flag = () => { ph.setAttribute("aria-invalid", "true"); document.getElementById("pherr").innerText = "Enter a valid phone number"; };
    ph.addEventListener("input", flag); ph.addEventListener("change", flag); flag();
  }
}
function render() {
  const last = step === STEPS.length - 1;
  const body = typeof STEPS[step] === "function" ? STEPS[step]() : STEPS[step];
  visited.push((body.match(/<h3>(.*?)<\\/h3>/) || [, "?"])[1]);
  document.getElementById("host").innerHTML = (KIND.startsWith("native")
    ? `<dialog open data-testid="dialog" class="ekf1 ekf2" style="position:static;border:1px solid #000;padding:12px"><header><h2>Apply to Acme</h2></header>`
    : `<div class="jobs-easy-apply-modal" role="dialog" aria-label="Apply to Acme" style="border:1px solid #000;padding:12px">`) + `
    <div id="body">${body}</div><div id="err" class="artdeco-inline-feedback--error"></div>
    ${step === 0 ? "" : '<button type="button" aria-label="Back to previous step" id="back">Back</button>'}
    ${step < STEPS.length - 2 ? '<button type="button" id="next" aria-label="Continue to next step">Next</button>' : ""}
    ${step === STEPS.length - 2 ? '<button type="button" id="next" aria-label="Review your application">Review</button>' : ""}
    ${last ? '<button type="button" id="submit" aria-label="Submit application">Submit application</button>' : ""}
    <button type="button" aria-label="Dismiss" id="dismiss">X</button>` + (KIND.startsWith("native") ? `</dialog>` : `</div>`);
  for (const [k, v] of Object.entries(state)) { const el = document.querySelector('#body [name="' + k + '"]'); if (el && el.type !== "file" && el.type !== "checkbox" && el.type !== "radio") el.value = v; }
  wire();
  const n = document.getElementById("next");
  if (n) n.onclick = () => { collect(); if (!valid()) { document.getElementById("err").innerText = "Please enter a valid answer"; return; } step++; render(); };
  const b = document.getElementById("back"); if (b) b.onclick = () => { collect(); step--; render(); };
  const s = document.getElementById("submit");
  if (s) s.onclick = async () => {
    collect(); const fd = new FormData(); for (const [k, v] of Object.entries(state)) fd.append(k, v);
    fd.append("steps", visited.join("|"));
    await fetch("/submit", {method: "POST", body: fd});
    if (KIND === "stuck") {           // the dialog keeps the form; Submit goes disabled and a notice NEGATES that the application was sent
      s.disabled = true; s.innerText = "Submitting...";
      document.getElementById("err").innerText = "We couldn't confirm your application was sent. Please try again.";
      return;
    }
    if (KIND === "post_checkpoint") { location.href = "/checkpoint/challenge"; return; }
    if (KIND === "already") { document.getElementById("host").innerHTML = '<div role="dialog"><h2>Application sent</h2><p>You\\'ve already applied to this job.</p></div>'; return; }
    if (KIND === "toast") { document.getElementById("host").innerHTML = ""; document.getElementById("banner").innerText = "Application sent"; return; }
    if (KIND === "page_status" || KIND === "page_status_old") {      // LinkedIn closes the dialog and shows the job's application status on the page
      document.getElementById("host").innerHTML = "";
      document.getElementById("banner").innerHTML = '<section><h2>Application status</h2><ul><li><div>Application submitted</div><div>'   // one line each, as live
        + (KIND === "page_status" ? "now" : "3 days ago") + '</div><div><a href="#">Go to company site</a></div></li></ul></section>';
      return;
    }
    document.getElementById("host").innerHTML = KIND.startsWith("native")
      ? '<dialog open data-testid="dialog"><h2>Application sent</h2><p>Your application was sent to Acme</p><button type="button">Done</button></dialog>'
      : '<div role="dialog"><h2>Application sent</h2><p>Your application was sent to Acme</p><button type="button">Done</button></div>';
  };
  document.getElementById("dismiss").onclick = () => { document.getElementById("host").innerHTML = ""; };
}
const eb = document.getElementById("easy"); if (eb) eb.onclick = () => {
  step = 0;
  if (KIND === "native_slow") {        // LinkedIn shows the dialog with only a spinner for a few seconds before the first step appears
    document.getElementById("host").innerHTML = '<dialog open data-testid="dialog"><header><h2>Apply to Acme</h2></header><button type="button" aria-label="Dismiss">X</button><div class="spinner">loading</div></dialog>';
    setTimeout(render, 2500); return;
  }
  render(); };
const xb = document.getElementById("extapply"); if (xb) xb.onclick = () => { window.open("/ext/acme/42?gh_jid=42", "_blank"); };
</script></body></html>"""
EASY = '<button id="easy" class="jobs-apply-button" aria-label="Easy Apply to Software Engineer at Acme">Easy Apply</button>'
EXTERNAL = '<button id="extapply" class="jobs-apply-button" aria-label="Apply on company website">Apply</button>'
EXTERNAL_LINK = ('<a class="jobs-apply-button" href="/jobs/view/externalApply/4242?url=https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F42%3Fgh_jid%3D42'
                 '&amp;urlHash=abcd">Apply</a>')
APPLIED = '<p>Applied 3 days ago</p><a href="/jobs/applied">See application</a>'
CHECKPOINT = b"<html><head><title>Security Verification | LinkedIn</title></head><body><h1>Let's do a quick security check</h1><p>We noticed unusual activity.</p></body></html>"
MFA = (b"<html><head><title>Verification | LinkedIn</title></head><body><h1>Two-step verification</h1>"
       b"<p>Enter the 6-digit code we sent to your email.</p><input name=pin autocomplete=one-time-code></body></html>")
LOGIN = b"<html><head><title>LinkedIn Login</title></head><body><h1>Sign in</h1><form><input name=session_key><input name=session_password type=password></form></body></html>"
EXT_ATS = b"<html><head><title>Acme careers</title></head><body><h1>Apply: Software Engineer</h1><form><input name=first_name></form></body></html>"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, body: bytes, code=200, extra=None):
        self.send_response(code); self.send_header("Content-Type", "text/html")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        HITS.append(self.path)
        path, _, q = self.path.partition("?")
        kind = (q.split("kind=")[1].split("&")[0] if "kind=" in q else "ok")
        if path.startswith("/checkpoint"):
            return self._send(CHECKPOINT)
        if path.startswith("/login"):
            return self._send(LOGIN)
        if path.startswith("/ext/"):
            return self._send(EXT_ATS)
        if path == "/feed/":
            return self._send(b"<html><head><title>Feed | LinkedIn</title></head><body><h1>Your feed</h1></body></html>")
        if kind == "checkpoint":
            return self._send(b"", 302, {"Location": "/checkpoint/challenge"})
        if kind == "login":
            return self._send(b"", 302, {"Location": "/login?session_redirect=1"})
        if kind == "unusual":
            return self._send(CHECKPOINT)
        if kind == "mfa":
            return self._send(MFA)
        apply = {"external": EXTERNAL, "external_link": EXTERNAL_LINK, "applied": APPLIED}.get(kind, EASY)
        self._send((PAGE % {"apply": apply, "kind": kind}).encode())

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        SUBMISSIONS.append(data)
        self._send(b"ok")


def serve():
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"
