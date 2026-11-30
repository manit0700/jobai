"""Page-side JavaScript for the application engine: field extraction, captcha detection, page snapshot, apply-link finder."""
EXTRACT_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
                      return (r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'); };
  const fileShown = el => { if (el.checkVisibility && el.checkVisibility()) return true;      // a native file box is often hidden behind a visible button
    const root = el.getRootNode ? el.getRootNode() : document;
    const lab = (el.id && root.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label');
    if (lab && lab.checkVisibility && lab.checkVisibility()) return true;
    const p = el.parentElement; return !!(p && p.checkVisibility && p.checkVisibility()); };
  const txt = el => (el && el.innerText ? el.innerText : '').replace(/\s+/g, ' ').trim();
  const ownLabelShown = el => { const root = el.getRootNode ? el.getRootNode() : document;     // a styled radio/checkbox: hidden input, visible label OF ITS OWN
    const lab = (el.id && root.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label');
    return !!(lab && lab.checkVisibility && lab.checkVisibility() && txt(lab)); };
  const deepAll = (root, sel) => { const o = [...root.querySelectorAll(sel)];
    for (const e of root.querySelectorAll('*')) if (e.shadowRoot) o.push(...deepAll(e.shadowRoot, sel)); return o; };
  const rootOf = el => (el.getRootNode ? el.getRootNode() : document);
  const byId = (el, i) => { const r = rootOf(el); return (r.getElementById ? r.getElementById(i) : null) || document.getElementById(i); };
  const NOISE = /search|keyword|newsletter|subscribe|job.?alert|\bq\b/i;
  const NOISE_PH = /^\s*(search (for )?(jobs?|roles?|careers?|positions?|openings?|keywords?|by)|keywords?\b|enter (a )?keywords?)/i;      // "Search schools..." is a real field
  const noise = el => !!el.closest('[role="search"]') || el.type === 'search' || NOISE.test((el.name || '') + ' ' + (el.id || '')) || NOISE_PH.test(el.placeholder || '');
  const markedRequired = lab => { if (!lab) return false;                        // a label can carry its asterisk in CSS (::after) or in a class, not in its text
    try { return /required/i.test(typeof lab.className === 'string' ? lab.className : '') || /\*/.test(getComputedStyle(lab, '::after').content || '') || /\*/.test(getComputedStyle(lab, '::before').content || ''); }
    catch (e) { return false; } };
  const labelElOf = el => { const root = rootOf(el);
    let l = el.id ? root.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
    l = l || el.closest('label'); if (l) return l;
    const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend, label'); if (lg && !lg.contains(el)) return lg;
    let w = el.parentElement;
    for (let i = 0; i < 6 && w; i++, w = w.parentElement) {
      const ctl = [...w.querySelectorAll('input, select, textarea')].filter(c => c.type !== 'hidden' && !c.closest('[aria-hidden="true"]'));
      if (ctl.length > 1) break;
      const lab = w.querySelector('label, legend, [class*="label" i]'); if (lab && !lab.contains(el)) return lab; }
    return null; };
  const labelOf = el => {
    let t = '';
    if (el.id) { const l = rootOf(el).querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = txt(l); }
    if (!t) { const l = el.closest('label'); if (l) t = txt(l); }
    if (!t) { const a = el.getAttribute('aria-labelledby');
              if (a) t = a.split(' ').map(i => txt(byId(el, i))).join(' ').trim(); }
    if (!t) t = el.getAttribute('aria-label') || '';
    if (!t) { const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend'); if (lg) t = txt(lg); }
    if (!t) { const q = el.closest('.application-question, li[class*="question"]');
              const lab = q && q.querySelector('.application-label, .text, label'); if (lab) t = txt(lab); }
    if (!t) { let w = el.parentElement;                      // climb to the wrapper that holds this one control and its label
              for (let i = 0; i < 6 && w && !t; i++, w = w.parentElement) {
                const ctl = [...w.querySelectorAll('input, select, textarea')].filter(c => c.type !== 'hidden' && !c.closest('[aria-hidden="true"]'));
                if (ctl.length > 1 && !el.closest('[role="radiogroup"],fieldset')) break;     // too wide: that label belongs to another field
                const lab = w.querySelector('label,legend,[class*="label"],[class*="Label"]');
                if (lab && !lab.contains(el) && txt(lab)) t = txt(lab); } }
    if (!t) t = el.placeholder || el.name || '';
    return t;
  };
  const optLabel = el => { let t = '';
    if (el.id) { const l = rootOf(el).querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = txt(l); }
    if (!t) { const l = el.closest('label'); if (l) t = txt(l); }
    return t || (el.getAttribute('aria-label') || '').trim() || el.value; };    // LinkedIn's saved-resume radios: empty <label for>, value 'on', name in aria-label
  const groupHead = el => {                              // the question heading: first label/legend/heading inside the smallest ancestor holding the whole group
    const root = rootOf(el); if (!el.name) return null;
    const radios = [...root.querySelectorAll(`input[type="radio"]`)].filter(r => r.name === el.name);
    const ids = new Set(radios.map(r => r.id).filter(Boolean));
    let w = el.parentElement;
    while (w && !radios.every(r => w.contains(r))) w = w.parentElement;
    for (let i = 0; i < 3 && w; i++, w = w.parentElement) {
      if ([...w.querySelectorAll('input, select, textarea')].some(c => c.type !== 'hidden' && !radios.includes(c))) return null;    // a wider field's heading ("Phone") is not this group's question
      for (const c of w.querySelectorAll('legend, label, [class*="heading" i], [class*="question" i][class*="title" i], h1, h2, h3, h4, h5, h6')) {
        if (c.querySelector('input, select, textarea') || (c.tagName === 'LABEL' && ids.has(c.getAttribute('for') || '')) || !txt(c) || txt(c).length < 2) continue;
        if (radios.some(r => c.contains(r))) continue;
        return c; } }
    return null; };
  const groupLabelOf = el => {
    const fs = el.closest('fieldset'); const lg = fs && fs.querySelector('legend'); if (lg && txt(lg)) return txt(lg);
    const rg = el.closest('[role="radiogroup"],[role="group"]');
    if (rg) { const a = rg.getAttribute('aria-labelledby');
              if (a) { const t = a.split(' ').map(i => txt(byId(el, i))).join(' ').trim(); if (t) return t; }
              if (rg.getAttribute('aria-label')) return rg.getAttribute('aria-label'); }
    const head = groupHead(el); if (head) return txt(head);
    let w = el.parentElement;
    for (let i = 0; i < 6 && w; i++, w = w.parentElement) {
      for (const c of w.children) {
        if (c.contains(el)) continue;
        if (/^(LABEL|LEGEND|P|SPAN|DIV|H\d)$/.test(c.tagName) && !c.querySelector('input,select,textarea')) {
          const t = txt(c); if (t && t.length > 3) return t; }
      }
    }
    return labelOf(el);
  };
  deepAll(document, '[data-jobai]').forEach(e => e.removeAttribute('data-jobai'));     // handles are renumbered on every pass and step
  // ...but each element also keeps a stable key for the whole page visit, so a field that appears mid-fill (e.g. race after
  // Hispanic/Latino) cannot inherit the handle of a field already filled and be skipped as done.
  const keyOf = el => { if (!el.hasAttribute('data-jobai-key')) { window.__jobaiKeyN = (window.__jobaiKeyN || 0) + 1;
    el.setAttribute('data-jobai-key', 'k' + window.__jobaiKeyN); } return el.getAttribute('data-jobai-key'); };
  const FIELDS = 'input, select, textarea';
  const score = root => deepAll(root, FIELDS).filter(e => { const t = (e.getAttribute('type') || e.tagName).toLowerCase();
    return !['hidden', 'submit', 'button', 'image', 'reset'].includes(t) && (t === 'file' ? fileShown(e) : vis(e)) && !noise(e); }).length;
  let form = document; let best = 0;                      // the application form is the one with the most real fields, not the first <form>
  for (const f of document.querySelectorAll('form')) { const c = score(f); if (c > best) { best = c; form = f; } }
  if (score(document) > best + 2) form = document;
  const SCOPE_ROOT = null;                                 // linkedin.py swaps this for its dialog element
  if (SCOPE_ROOT) form = SCOPE_ROOT;
  const out = []; const groups = {}; let n = 0; const elOf = {};
  const aria = deepAll(form, '[role="combobox"]:not(input):not(select):not(textarea), button[aria-haspopup="listbox"]')
    .filter(e => !e.querySelector('input, select, textarea') && vis(e));
  for (const el of [...deepAll(form, FIELDS), ...aria]) {
    if (noise(el)) continue;
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (el.tagName === 'INPUT' && ['hidden', 'submit', 'button', 'image', 'reset'].includes(type)) continue;
    if (type === 'file' ? !fileShown(el) : ['radio', 'checkbox'].includes(type) ? !(vis(el) || ownLabelShown(el)) : !vis(el)) continue;      // a styled radio/checkbox hides its real input behind its own visible label
    if (el.getAttribute('aria-hidden') === 'true' || (el.tabIndex === -1 && !labelOf(el) && !el.name)) continue;   // validation shims
    el.setAttribute('data-jobai', String(n)); elOf[n] = el;
    const required = el.required || el.getAttribute('aria-required') === 'true' || /\*|\u2731|\(required\)/i.test(labelOf(el))
      || markedRequired(type === 'radio' ? (groupHead(el) || labelElOf(el)) : labelElOf(el))
      || !!el.closest('.required-field')                                                  // Lever: custom-question cards mark the answer box, not the input
      || (type === 'radio' && /[*\u2731]\s*$/.test(groupLabelOf(el)));                   // Lever: the question text ends in a heavy asterisk (U+2731)
    if (type === 'radio') {
      const g = el.name; if (!groups[g]) { groups[g] = {idx: out.length};
        out.push({h: n, key: keyOf(el), type: 'radio', label: groupLabelOf(el), name: g, required, options: [], handles: []}); }
      const f = out[groups[g].idx]; f.options.push(optLabel(el)); f.handles.push(n); if (required) f.required = true;
    } else if (type === 'checkbox') {
      out.push({h: n, key: keyOf(el), type: 'checkbox', label: optLabel(el) || labelOf(el), name: el.name, required, options: [], checked: el.checked});
    } else if (el.tagName === 'SELECT') {
      out.push({h: n, key: keyOf(el), type: 'select', label: labelOf(el), name: el.name, required,
                options: [...el.options].map(o => o.text.trim()).filter(t => t && !/^select|^choose|^--/i.test(t))});
    } else if (el.tagName === 'TEXTAREA') {
      out.push({h: n, key: keyOf(el), type: 'textarea', label: labelOf(el), name: el.name, required, value: el.value});
    } else if (type === 'file') {
      let ctx = ''; let w = el.parentElement;
      for (let i = 0; i < 4 && w && ctx.length < 20; i++, w = w.parentElement) ctx = txt(w).slice(0, 80);
      out.push({h: n, key: keyOf(el), type: 'file', label: labelOf(el), name: el.name, required, accept: el.accept || '', ctx});
    } else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox'
               || (el.tagName === 'INPUT' && /^(list|both)$/i.test(el.getAttribute('aria-autocomplete') || ''))) {   // LinkedIn's typeahead-input has only aria-autocomplete
      out.push({h: n, key: keyOf(el), type: 'combobox', label: labelOf(el), name: el.name, required, options: []});
    } else {
      out.push({h: n, key: keyOf(el), type: 'text', label: labelOf(el), name: el.name, required, value: el.value});
    }
    n++;
  }
  const yn = new Map();                                    // <button aria-pressed>Yes</button><button aria-pressed>No</button> pairs (Ashby and others)
  for (const b of deepAll(form, 'button[aria-pressed]')) { if (!vis(b) || !/^\s*(yes|no)\s*$/i.test(b.innerText || '')) continue;
    const box = b.parentElement; if (!yn.has(box)) yn.set(box, []); yn.get(box).push(b); }
  for (const [box, bs] of yn) { if (bs.length < 2) continue;
    let lab = null, w = box;
    for (let i = 0; i < 4 && w && !lab; i++, w = w.parentElement) { const c = [...w.querySelectorAll('label, legend, [class*="label" i], [class*="title" i]')].find(x => !x.contains(box) && txt(x) && !/^(yes|no)$/i.test(txt(x))); if (c) lab = c; }
    const handles = bs.map(b => { b.setAttribute('data-jobai', String(n)); elOf[n] = b; return n++; });
    out.push({h: handles[0], key: keyOf(bs[0]), type: 'radio', label: lab ? txt(lab) : '', name: 'yn' + handles[0], required: markedRequired(lab) || bs.some(b => b.getAttribute('aria-required') === 'true'),
              options: bs.map(b => txt(b)), handles, click: true}); }
  for (const g of deepAll(form, '[role="radiogroup"]')) {                              // ARIA radio groups drawn with divs (Workable): role="radio", aria-checked
    const rs = [...g.querySelectorAll('[role="radio"]')].filter(r => r.tagName !== 'INPUT' && vis(r));
    if (rs.length < 2 || [...g.querySelectorAll('input[type="radio"]')].some(i => i.getAttribute('aria-hidden') !== 'true')) continue;   // real visible radios are handled natively; aria-hidden shims are not
    const lid = g.getAttribute('aria-labelledby');
    const labEl = lid ? byId(g, lid.split(' ')[0]) : null;
    const label = (lid ? lid.split(' ').map(i => txt(byId(g, i))).join(' ').trim() : '') || g.getAttribute('aria-label') || '';
    const handles = rs.map(r => { r.setAttribute('data-jobai', String(n)); elOf[n] = r; return n++; });
    const opt = r => { let t = txt(r); if (t) return t;
      const ids = (r.getAttribute('aria-labelledby') || '').split(' ').filter(Boolean); for (const i of ids.slice(1)) { t = txt(byId(r, i)); if (t) return t; }
      return r.getAttribute('aria-label') || ''; };
    out.push({h: handles[0], key: keyOf(rs[0]), type: 'radio', label, name: 'aria' + handles[0], click: true, handles, options: rs.map(opt),
              required: g.getAttribute('aria-required') === 'true' || rs.some(r => r.getAttribute('aria-required') === 'true') || markedRequired(labEl) || /\*\s*$/.test(label)}); }
  const secOf = el => { const s = el.closest('section, fieldset, [class*="section" i], [class*="group" i]');
    if (!s) return ''; const h = s.querySelector('h1,h2,h3,h4,h5,legend,[class*="title" i],[class*="heading" i]'); return h ? txt(h).slice(0, 70) : ''; };
  for (const f of out) { const e = elOf[f.h]; f.sec = e ? secOf(e) : ''; }
  return out;
}
"""

CAPTCHA_VISIBLE_JS = r"""
() => {
  // A real challenge is a visible checkbox/puzzle. The invisible reCAPTCHA badge (a small corner logo) is NOT one.
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
                      return r.width > 80 && r.height > 40 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const frames = [...document.querySelectorAll('iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"]')];
  for (const f of frames) {
    if (/size=invisible/.test(f.src || '')) continue;
    if (f.closest('.grecaptcha-badge')) continue;
    if (vis(f)) return true;
  }
  return [...document.querySelectorAll('.g-recaptcha, .h-captcha, .cf-turnstile')]
    .filter(e => !e.closest('.grecaptcha-badge') && e.getAttribute('data-size') !== 'invisible').some(vis);
}
"""

AFTER_SUBMIT_JS = r"""
() => {
  // Evidence of what the page looks like after the submit click: where it is, what it says, and whether a bot check sits on it.
  const q = s => [...document.querySelectorAll(s)];
  const widget = q('.cf-turnstile, iframe[src*="turnstile"], input[name="cf-turnstile-response"], [data-sitekey]').length > 0
              || !!document.querySelector('script[src*="turnstile"]');
  const tok = q('input[name="cf-turnstile-response"], textarea[name="g-recaptcha-response"], input[name="h-captcha-response"]');
  return {url: location.href, title: document.title, text: (document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 500),
          challenge_widget: widget, challenge_token_present: tok.some(t => (t.value || '').length > 0),
          alerts: q('[role="alert"], [aria-live="assertive"]').map(e => (e.innerText || '').trim()).filter(Boolean).slice(0, 3)};
}
"""

SNAP_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
                      return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const fileShown = el => { if (el.checkVisibility && el.checkVisibility()) return true;      // a native file box is often hidden behind a visible button
    const root = el.getRootNode ? el.getRootNode() : document;
    const lab = (el.id && root.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label');
    if (lab && lab.checkVisibility && lab.checkVisibility()) return true;
    const p = el.parentElement; return !!(p && p.checkVisibility && p.checkVisibility()); };
  const deepAll = (root, sel) => { const o = [...root.querySelectorAll(sel)];
    for (const e of root.querySelectorAll('*')) if (e.shadowRoot) o.push(...deepAll(e.shadowRoot, sel)); return o; };
  const NOISE = /search|keyword|newsletter|subscribe|job.?alert|\bq\b/i;
  const NOISE_PH = /^\s*(search (for )?(jobs?|roles?|careers?|positions?|openings?|keywords?|by)|keywords?\b|enter (a )?keywords?)/i;
  const noise = el => !!el.closest('[role="search"]') || el.type === 'search' || NOISE.test((el.name || '') + ' ' + (el.id || '')) || NOISE_PH.test(el.placeholder || '');
  const real = deepAll(document, 'input, select, textarea, [role="combobox"]:not(input):not(select):not(textarea)').filter(e => {
    const t = (e.getAttribute('type') || e.tagName).toLowerCase();
    if (e.tagName === 'INPUT' && ['hidden', 'submit', 'button', 'image', 'reset', 'checkbox', 'radio'].includes(t)) return false;
    return !noise(e) && (t === 'file' ? fileShown(e) : vis(e)); });
  const boxes = deepAll(document, 'input[type="checkbox"], input[type="radio"]').filter(e => vis(e) && !noise(e)).length;
  const CHALLENGE = /captcha-delivery\.com|datadome|perimeterx|px-cdn\.net|px-client\.net|challenges\.cloudflare\.com\/cdn-cgi|\/cdn-cgi\/challenge-platform/i;
  const challenge_script = [...document.querySelectorAll('script')].some(s => CHALLENGE.test(s.src || '') || CHALLENGE.test((s.textContent || '').slice(0, 2000)));
  return {fields: real.length + Math.min(boxes, 3), files: real.filter(e => e.type === 'file').length, challenge_script,
          password: deepAll(document, 'input[type="password"]').some(vis), forms: document.forms.length,
          text: (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim().slice(0, 3000)};
}
"""
ENTRY_JS = r"""
([src, bad]) => {
  const rx = new RegExp(src, 'i'), nx = new RegExp(bad, 'i');
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
                      return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  document.querySelectorAll('[data-jobai-entry]').forEach(e => e.removeAttribute('data-jobai-entry'));
  let best = null, rank = 9;
  for (const el of document.querySelectorAll('a[href], button, [role="button"], [role="link"], input[type="button"], input[type="submit"]')) {
    if (!vis(el)) continue;
    const t = (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    if (!t || t.length > 40 || !rx.test(t) || nx.test(t)) continue;
    const href = el.getAttribute('href') || '';
    if (/^(mailto:|tel:|javascript:|#)/i.test(href)) continue;
    const r = /apply|application|oneclick/i.test(href) ? 0 : href ? 1 : 2;
    if (r < rank) { rank = r; best = el; }
  }
  if (!best) return null;
  best.setAttribute('data-jobai-entry', '1');
  return {text: (best.innerText || best.value || '').replace(/\s+/g, ' ').trim().slice(0, 40), href: best.href || ''};
}
"""



EMPTY_REQUIRED_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = el => (el && el.innerText ? el.innerText : '').replace(/\s+/g, ' ').trim();
  const marked = lab => { try { return /required/i.test(typeof lab.className === 'string' ? lab.className : '') || /\*/.test(getComputedStyle(lab, '::after').content || '') || /[*\u2731]\s*$/.test(txt(lab)); } catch (e) { return false; } };
  const chosen = el => { let w = el.parentElement;                                       // react-select style: the choice is shown beside the (empty) input
    for (let i = 0; i < 5 && w; i++, w = w.parentElement)
      for (const sv of w.querySelectorAll('[class*="single-value" i], [class*="singleValue" i], [class*="multi-value" i], [class*="multiValue" i]'))
        if (txt(sv) && !/^(select|choose|--)/i.test(txt(sv))) return true;
    return false; };
  const answered = root => {
    const ins = [...root.querySelectorAll('input, select, textarea')].filter(c => !['hidden', 'submit', 'button'].includes(c.type));
    if (root.querySelector('button[aria-pressed="true"]')) return true;
    for (const ce of root.querySelectorAll('[contenteditable="true"]')) if (txt(ce)) return true;                 // rich-text answer boxes
    for (const c of ins) {
      if ((c.type === 'radio' || c.type === 'checkbox') && c.checked) return true;
      if (c.type === 'file' && c.files && c.files.length) return true;
      if (!['radio', 'checkbox', 'file'].includes(c.type) && (c.value || '').trim()) return true; }
    if (root.querySelector('[class*="fileName" i], [class*="file-name" i], [class*="uploaded" i], [class*="filename" i]')) return true;     // a custom upload widget showing the file
    const cb = root.querySelector('[role="combobox"]:not(input)'); if (cb && txt(cb) && !/^(select|choose|--)/i.test(txt(cb))) return true;
    for (const sv of root.querySelectorAll('[class*="single-value" i], [class*="singleValue" i], [class*="multi-value" i], [class*="multiValue" i], [class*="selected-value" i], [class*="selectedValue" i]'))
      if (txt(sv) && !/^(select|choose|--)/i.test(txt(sv))) return true;                  // react-select style dropdowns show the choice outside their input
    return false; };
  const groupAnswered = c => { let w = c.parentElement;                                   // a list of tick-boxes each flagged required: ticking one satisfies the list
    for (let i = 0; i < 5 && w; i++, w = w.parentElement) { const boxes = [...w.querySelectorAll('input[type="checkbox"]')];
      if (boxes.length >= 3) return boxes.some(b => b.checked); }
    return false; };
  const COND = /^\s*(if|when)\b.{0,140}\b(selected|chose|chosen|checked|picked|answered|applicable)\b/i;   // 'If "X" was selected, please explain...' only applies to that choice
  const missing = new Set();
  for (const lab of document.querySelectorAll('label, legend')) {
    if (!vis(lab) || !marked(lab) || lab.closest('[aria-hidden="true"]') || COND.test(txt(lab))) continue;
    const box = (lab.parentElement && lab.parentElement.closest('fieldset, [class*="fieldEntry"], [class*="field-entry"], [class*="question" i], [class*="form-group"], [class*="field" i]')) || lab.parentElement;
    if (!box || !vis(box)) continue;
    const hasControl = box.querySelector('input:not([type="hidden"]), select, textarea, button[aria-pressed], [role="combobox"], [role="radio"], [contenteditable="true"]');
    const cbx = box.querySelector('input[type="checkbox"]');
    if (hasControl && !answered(box) && !(cbx && groupAnswered(cbx))) missing.add(txt(lab).slice(0, 90)); }
  for (const box of document.querySelectorAll('.required-field')) {                          // Lever custom-question cards: the required flag is on the answer box
    if (!vis(box) || box.closest('[aria-hidden="true"]') || answered(box)) continue;
    const cbx = box.querySelector('input[type="checkbox"]'); if (cbx && groupAnswered(cbx)) continue;
    if (!box.querySelector('input:not([type="hidden"]), select, textarea, [role="combobox"], [contenteditable="true"]')) continue;
    const q = box.closest('.application-question, li, [class*="question" i]');
    const lab = q && q.querySelector('.application-label .text, .application-label, label');
    const nm = (lab ? txt(lab) : 'a required question').slice(0, 90);
    if (!COND.test(nm)) missing.add(nm); }
  for (const c of document.querySelectorAll('input[required], select[required], textarea[required], [aria-required="true"]')) {
    if (c.type === 'hidden' || c.type === 'submit' || (c.type !== 'file' && !vis(c)) || c.closest('[aria-hidden="true"]')) continue;
    if (c.getAttribute('role') === 'radio' && c.tagName !== 'INPUT') {                       // ARIA radio group (Workable): answered when one choice is aria-checked
      const g = c.closest('[role="radiogroup"]'); if (g && [...g.querySelectorAll('[role="radio"]')].some(r => r.getAttribute('aria-checked') === 'true')) continue;
      const lid = g && g.getAttribute('aria-labelledby'); const nm0 = (lid ? lid.split(' ').map(i => txt(document.getElementById(i))).join(' ').trim() : '') || (g && g.getAttribute('aria-label')) || 'a radio question';
      if (!COND.test(nm0)) missing.add(nm0.slice(0, 90)); continue; }
    if (c.tabIndex === -1 && c.type !== 'file') continue;                                 // validation shims are not what a person fills
    if ((c.getAttribute('role') === 'combobox' || /select/i.test(c.className || '')) && chosen(c)) continue;
    if (c.type === 'radio') { const g = [...document.querySelectorAll('input[type="radio"]')].filter(r => r.name === c.name); if (g.some(r => r.checked)) continue; }
    else if (c.type === 'checkbox') { if (c.checked || groupAnswered(c)) continue; }
    else if (c.type === 'file') { if (c.files && c.files.length) continue; if (!vis(c.parentElement || c)) continue; }
    else if ((c.value || '').trim() || (c.getAttribute('role') === 'combobox' && txt(c))) continue;
    const l = (c.id && document.querySelector(`label[for="${CSS.escape(c.id)}"]`)) || c.closest('label');
    const nm = (l ? txt(l) : (c.getAttribute('aria-label') || c.name || c.placeholder || 'a required field')).slice(0, 90);
    if (!COND.test(nm)) missing.add(nm); }
  return [...missing].slice(0, 12);
}
"""

INVALID_FILLED_JS = r"""
() => {
  // Fields that hold a value the page itself calls invalid (native constraints such as pattern/type/min/max, or aria-invalid set by its own checks).
  // Empty fields are not listed here: an empty required field is reported by the fill step and EMPTY_REQUIRED_JS.
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const SKIP = ['checkbox', 'radio', 'file', 'hidden', 'submit', 'button', 'reset', 'password', 'image'];
  const out = new Set();
  for (const el of document.querySelectorAll('input, select, textarea')) {
    if (SKIP.includes(el.type) || !vis(el) || !(el.value || '').trim()) continue;
    const flagged = el.getAttribute('aria-invalid') === 'true' || (el.checkValidity && !el.checkValidity());
    if (!flagged) continue;
    const l = (el.labels && el.labels[0]) ? (el.labels[0].innerText || '') : '';
    out.add((l || el.getAttribute('aria-label') || el.placeholder || el.name || 'a field').replace(/\s+/g, ' ').trim().slice(0, 90));
  }
  return [...out].slice(0, 12);
}
"""
