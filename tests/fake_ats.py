"""A fake Greenhouse-style application site for testing the filler offline."""
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

FORM = """<html><body><h1>Software Engineer</h1>
<form method="POST" action="/submit" enctype="multipart/form-data">
 <label for="first_name">First Name *</label><input id="first_name" name="first_name" required>
 <label for="last_name">Last Name *</label><input id="last_name" name="last_name" required>
 <label for="email">Email *</label><input id="email" name="email" type="email" required>
 <label for="phone">Phone</label><input id="phone" name="phone">
 <label for="resume">Resume/CV *</label><input id="resume" name="resume" type="file" required>
 <label for="li">LinkedIn Profile</label><input id="li" name="li">
 <label for="auth">Are you legally authorized to work in the United States? *</label>
 <select id="auth" name="auth" required><option value="">Select...</option><option>Yes</option><option>No</option></select>
 <fieldset><legend>Will you now or in the future require sponsorship? *</legend>
  <label><input type="radio" name="spons" value="y" required> Yes</label>
  <label><input type="radio" name="spons" value="n"> No</label></fieldset>
 <label for="gender">Gender</label>
 <select id="gender" name="gender"><option value="">Select...</option><option>Male</option><option>Female</option>
  <option>Decline to self-identify</option></select>
 %(extra)s
 <label><input type="checkbox" name="consent" required> I acknowledge the privacy notice *</label>
 <label><input type="checkbox" name="sms"> Send me SMS marketing updates</label>
 <button type="submit">Submit Application</button>
</form></body></html>"""

ESSAY = '<label for="why">Why do you want to work at Acme? *</label><textarea id="why" name="why" required></textarea>'
UNKNOWN = '<label for="fav">What is the name of your first pet? *</label><input id="fav" name="fav" required>'   # no rule, no model: nothing safe to answer
CAPTCHA = '<div class="g-recaptcha" style="width:304px;height:78px;border:1px solid #999">captcha</div>'
TWO_UPLOADS = """<div class="f"><div>Resume/CV *</div><input name="resume" type="file" required></div>
<div class="f"><div>Cover Letter</div><input name="cover" type="file"></div>"""
VERIFY_PAGE = b"<html><body><h2>Enter the security code we emailed you</h2><form method=POST action=/submit><input name=security_code maxlength=8><button type=submit>Submit</button></form></body></html>"
VERIFY_OWNER_PAGE = VERIFY_PAGE.replace(b"<h2>", b"<div style='height:3000px'></div><h2>").replace(b"</body>",
    b"<script>setTimeout(()=>{const i=document.querySelector('[name=security_code]');const r=i.getBoundingClientRect();"
    b"i.value=(document.activeElement===i&&r.top>=0&&r.bottom<=innerHeight)?'SHOWN123':'OWNER123';"
    b"document.querySelector('form').submit()},2500)</script></body>")   # stands in for the owner typing the code; records whether the box was put in view with the cursor in it
SUBMISSIONS: list[bytes] = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        extra = ESSAY if "essay" in self.path else UNKNOWN if "unknown" in self.path else CAPTCHA if "captcha" in self.path else ""
        form = FORM % {"extra": extra}
        co = self.path.partition("co=")[2].split("&")[0]            # the employer named on the page, as on every real posting
        if co:
            form = form.replace("<h1>Software Engineer</h1>", f"<h1>Software Engineer at {co}</h1>")
        if "uploads" in self.path:      # two unlabeled-by-for upload boxes instead of the single labeled one
            form = form.replace('<label for="resume">Resume/CV *</label><input id="resume" name="resume" type="file" required>', TWO_UPLOADS)
        if "verify" in self.path:
            form = form.replace('action="/submit"', 'action="/submit?v=1&owner=1"' if "owner" in self.path else 'action="/submit?v=1"')
        body = form.encode()
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); data = self.rfile.read(n)
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
        if "v=1" in self.path:                      # first submit of a verify-flow form asks for the emailed code
            self.wfile.write(VERIFY_OWNER_PAGE if "owner=1" in self.path else VERIFY_PAGE); return
        SUBMISSIONS.append(data)
        self.wfile.write(b"<html><body><h2>Thank you for applying!</h2></body></html>")


def serve():
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"
