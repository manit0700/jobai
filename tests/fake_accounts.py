"""A synthetic employer career site with accounts (127.0.0.1 only). Nothing here is a real employer: it registers, verifies, logs in, can show a CAPTCHA or an MFA step, and
records what it received so tests can prove what JobAI did and did not send."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

REGISTER = """<html><body><h1>Create your candidate account</h1>%(extra)s
<form method="POST" action="/register%(q)s">
 <label for="fn">First name *</label><input id="fn" name="first_name" required>
 <label for="ln">Last name *</label><input id="ln" name="last_name" required>
 <label for="em">Email address *</label><input id="em" name="email" type="email" required>
 <label for="pw">Password *</label><input id="pw" name="password" type="password" required>
 <label for="pw2">Confirm password *</label><input id="pw2" name="password2" type="password" required>
 %(terms)s
 <label><input type="checkbox" name="marketing"> Send me job alerts and marketing updates</label>
 <button type="submit">Create account</button></form></body></html>"""
TERMS = '<label><input type="checkbox" name="terms" required> I agree to the Terms of Service and Privacy Policy *</label>'
LOGIN = """<html><body><h1>Sign in</h1>%(extra)s<form method="POST" action="/login">
 <label for="em">Email address</label><input id="em" name="email" type="email">
 <label for="pw">Password</label><input id="pw" name="password" type="password">
 <button type="submit">Sign in</button></form><a href="/forgot">Forgot your password?</a></body></html>"""


class Site:
    def __init__(self):
        self.users: dict[str, dict] = {}
        self.posts: list[dict] = []
        self.resets: list[str] = []
        self.srv = None
        self.base = ""

    def start(self):
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _html(self, body, code=200):
                b = body.encode()
                self.send_response(code); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

            def do_GET(self):
                u = urlsplit(self.path); q = parse_qs(u.query)
                if u.path == "/register":
                    extra = "<p>Verify you are human (CAPTCHA)</p>" if "captcha" in q else ""
                    return self._html(REGISTER % {"extra": extra, "terms": "" if "noterms" in q else TERMS, "q": "?" + u.query if u.query else ""})
                if u.path == "/login":
                    return self._html(LOGIN % {"extra": "<p>Verify you are human (CAPTCHA)</p>" if "captcha" in q else ""})
                if u.path == "/verify":
                    tok = q.get("token", [""])[0]
                    for usr in site.users.values():
                        if usr["token"] == tok:
                            usr["verified"] = True
                            return self._html("<html><body><h2>Your email has been successfully verified.</h2></body></html>")
                    return self._html("<html><body>Invalid link</body></html>", 404)
                if u.path == "/forgot":
                    site.resets.append("visited")
                    return self._html("<html><body>Reset your password</body></html>")
                return self._html("<html><body>not found</body></html>", 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0) or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
                u = urlsplit(self.path); q = parse_qs(u.query)
                if u.path == "/register":
                    site.posts.append({"email": form.get("email"), "terms": "terms" in form, "marketing": "marketing" in form, "pw_len": len(form.get("password", "")),
                                       "pw_match": form.get("password") == form.get("password2"), "first": form.get("first_name"), "last": form.get("last_name")})
                    em = form.get("email", "").lower()
                    if em in site.users:
                        return self._html("<html><body><p>An account with this email already exists.</p></body></html>")
                    site.users[em] = {"password": form.get("password"), "verified": False, "token": f"tok-{len(site.users)}-{abs(hash(em)) % 99999}"}
                    if "mfa" in q:
                        return self._html("<html><body><h2>Enter the verification code we sent to your phone</h2></body></html>")
                    return self._html("<html><body><h2>Check your email to verify your account.</h2><p>We have sent you an email with a verification link.</p></body></html>")
                if u.path == "/login":
                    usr = site.users.get(form.get("email", "").lower())
                    if usr and usr["password"] == form.get("password") and usr["verified"]:
                        return self._html("<html><body><h2>Welcome back</h2><a>My applications</a> <a>Sign out</a></body></html>")
                    if usr and not usr["verified"]:
                        return self._html("<html><body><p>Please verify your email before signing in.</p><a>Sign in</a></body></html>")
                    return self._html(LOGIN % {"extra": "<p>Invalid email or password.</p>"})
                return self._html("nope", 404)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        return self

    def stop(self):
        self.srv.shutdown()

    def token_for(self, email: str) -> str:
        return self.users[email.lower()]["token"]
