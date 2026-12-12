/* k3code docs: theme toggle, copy buttons, search, menu and "On this page" highlight.
   Everything here is an enhancement; the pages work without it. No libraries. */
(function () {
  "use strict";
  var doc = document.documentElement;
  var root = doc.getAttribute("data-root") || "";
  var live = document.getElementById("k3-live");

  function announce(text) {
    if (!live) return;
    live.textContent = "";
    window.setTimeout(function () { live.textContent = text; }, 30);
  }

  /* ---- theme ---------------------------------------------------------------------------- */
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function currentTheme() {
    return doc.dataset.theme || (media && media.matches ? "dark" : "light");
  }
  function labelThemeButtons() {
    var next = currentTheme() === "dark" ? "light" : "dark";
    document.querySelectorAll(".theme-toggle").forEach(function (btn) {
      btn.setAttribute("aria-label", "Switch to the " + next + " theme");
      btn.title = "Switch to the " + next + " theme";
    });
  }
  document.querySelectorAll(".theme-toggle").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var next = currentTheme() === "dark" ? "light" : "dark";
      doc.dataset.theme = next;
      try { localStorage.setItem("k3code-theme", next); } catch (e) { /* storage blocked */ }
      labelThemeButtons();
      announce(next === "dark" ? "Dark theme" : "Light theme");
    });
  });
  if (media && media.addEventListener) media.addEventListener("change", labelThemeButtons);
  labelThemeButtons();

  /* ---- copy buttons --------------------------------------------------------------------- */
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      var ok = false;
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      document.body.removeChild(area);
      if (ok) { resolve(); } else { reject(new Error("copy failed")); }
    });
  }
  document.querySelectorAll(".codeblock").forEach(function (block) {
    var btn = block.querySelector(".copy");
    var code = block.querySelector("pre code");
    if (!btn || !code) return;
    btn.addEventListener("click", function () {
      copyText(code.textContent).then(function () {
        btn.textContent = "Copied";
        btn.classList.add("done");
        announce("Copied");
        window.setTimeout(function () { btn.textContent = "Copy"; btn.classList.remove("done"); }, 1600);
      }, function () { announce("Copy failed. Select the text and copy it by hand."); });
    });
  });

  /* ---- menu: close the popover when the wide layout takes over --------------------------- */
  var nav = document.getElementById("k3-nav");
  var wide = window.matchMedia ? window.matchMedia("(min-width: 1024px)") : null;
  if (nav && wide && wide.addEventListener && nav.hidePopover) {
    wide.addEventListener("change", function (e) {
      if (e.matches && nav.matches(":popover-open")) nav.hidePopover();
    });
  }
  /* Close the menu when keyboard focus leaves it, so the focused control is never hidden behind it. */
  if (nav && nav.hidePopover) {
    nav.addEventListener("focusout", function (e) {
      var to = e.relatedTarget;
      if (to && !nav.contains(to) && nav.matches(":popover-open")) nav.hidePopover();
    });
  }

  /* ---- header height: anchor jumps land below the sticky header -------------------------- */
  var bar = document.querySelector(".topbar");
  if (bar && "ResizeObserver" in window) {
    new ResizeObserver(function () {
      doc.style.setProperty("--top", Math.ceil(bar.getBoundingClientRect().height) + 4 + "px");
    }).observe(bar);
  }

  /* ---- "On this page" highlight ---------------------------------------------------------- */
  var tocLinks = Array.prototype.slice.call(document.querySelectorAll(".toc a"));
  if (tocLinks.length && "IntersectionObserver" in window) {
    var byId = {};
    tocLinks.forEach(function (a) { byId[decodeURIComponent(a.hash.slice(1))] = a; });
    var visible = {};
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) { visible[entry.target.id] = entry.isIntersecting; });
      var first = null;
      document.querySelectorAll(".prose h2[id], .prose h3[id]").forEach(function (h) {
        if (!first && visible[h.id]) first = h.id;
      });
      if (!first) return;
      tocLinks.forEach(function (a) { a.classList.remove("is-active"); });
      if (byId[first]) byId[first].classList.add("is-active");
    }, { rootMargin: "-70px 0px -55% 0px" });
    document.querySelectorAll(".prose h2[id], .prose h3[id]").forEach(function (h) {
      if (byId[h.id]) observer.observe(h);
    });
  }

  /* ---- search ----------------------------------------------------------------------------- */
  var input = document.getElementById("k3-search");
  var list = document.getElementById("k3-results");
  if (!input || !list) return;
  var index = null;
  var loading = null;
  var results = [];
  var active = -1;
  var MAX_RESULTS = 12;

  function load() {
    if (index || loading) return loading;
    loading = fetch(root + "assets/search-index.json")
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (data) {
        index = data.map(function (e) {
          return { e: e, t: e.t.toLowerCase(), s: e.s.toLowerCase(), x: e.x.toLowerCase() };
        });
        return index;
      })
      .catch(function () { index = []; showMessage("Search is not available here."); });
    return loading;
  }

  function score(item, terms, phrase) {
    var total = 0;
    for (var i = 0; i < terms.length; i++) {
      var t = terms[i];
      var hit = 0;
      if (item.s.indexOf(t) !== -1) hit += 8;
      if (item.t.indexOf(t) !== -1) hit += 5;
      var at = item.x.indexOf(t);
      if (at !== -1) {
        hit += 2;
        var next = item.x.indexOf(t, at + t.length);
        if (next !== -1) hit += 1;
      }
      if (!hit) return 0;
      total += hit;
    }
    if (phrase.length > 2 && terms.length > 1) {
      if (item.s.indexOf(phrase) !== -1) total += 10;
      else if (item.x.indexOf(phrase) !== -1) total += 4;
    }
    return total;
  }

  function snippet(item, terms) {
    var x = item.e.x;
    var at = -1;
    for (var i = 0; i < terms.length && at === -1; i++) at = item.x.indexOf(terms[i]);
    var start = Math.max(0, at - 50);
    var text = x.slice(start, start + 150);
    return (start > 0 ? "…" : "") + text + (start + 150 < x.length ? "…" : "");
  }

  function showMessage(text) {
    list.innerHTML = "";
    var li = document.createElement("li");
    li.className = "empty";
    li.setAttribute("role", "presentation");
    li.textContent = text;
    list.appendChild(li);
    open(true);
  }

  function open(state) {
    list.hidden = !state;
    input.setAttribute("aria-expanded", state ? "true" : "false");
    if (!state) { active = -1; input.removeAttribute("aria-activedescendant"); }
  }

  function render(query) {
    var phrase = query.trim().toLowerCase();
    var terms = phrase.split(/\s+/).filter(Boolean);
    if (!terms.length) { open(false); list.innerHTML = ""; return; }
    results = index.map(function (item) { return { item: item, n: score(item, terms, phrase) }; })
      .filter(function (r) { return r.n > 0; })
      .sort(function (a, b) { return b.n - a.n; })
      .slice(0, MAX_RESULTS);
    active = -1;
    input.removeAttribute("aria-activedescendant");
    if (!results.length) { showMessage("No results for “" + query.trim() + "”"); return; }
    list.innerHTML = "";
    results.forEach(function (r, i) {
      var li = document.createElement("li");
      li.id = "k3-result-" + i;
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", "false");
      var a = document.createElement("a");
      a.href = root + r.item.e.u;
      a.tabIndex = -1;
      var title = document.createElement("strong");
      title.textContent = r.item.e.s ? r.item.e.t + " › " + r.item.e.s : r.item.e.t;
      var text = document.createElement("span");
      text.textContent = snippet(r.item, terms);
      a.appendChild(title);
      a.appendChild(text);
      li.appendChild(a);
      list.appendChild(li);
    });
    open(true);
    announce(results.length + (results.length === 1 ? " result" : " results"));
  }

  function setActive(i) {
    var items = list.querySelectorAll("[role=option]");
    if (!items.length) return;
    active = (i + items.length) % items.length;
    items.forEach(function (li, n) { li.setAttribute("aria-selected", n === active ? "true" : "false"); });
    input.setAttribute("aria-activedescendant", items[active].id);
    items[active].scrollIntoView({ block: "nearest" });
  }

  input.addEventListener("focus", load);
  input.addEventListener("input", function () {
    var q = input.value;
    var p = load();
    if (index) { render(q); } else if (p) { p.then(function () { if (input.value === q) render(q); }); }
  });
  input.addEventListener("keydown", function (e) {
    if (e.key === "ArrowDown") { e.preventDefault(); if (list.hidden && input.value) render(input.value); setActive(active + 1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setActive(active - 1); }
    else if (e.key === "Enter") {
      var items = list.querySelectorAll("[role=option] a");
      var target = items[active >= 0 ? active : 0];
      if (target && !list.hidden) { e.preventDefault(); window.location.href = target.href; }
    } else if (e.key === "Escape") {
      if (!list.hidden) { e.preventDefault(); open(false); } else { input.value = ""; input.blur(); }
    }
  });
  document.addEventListener("click", function (e) {
    if (!e.target.closest || !e.target.closest(".search")) open(false);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
    var t = e.target;
    var tag = t && t.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (t && t.isContentEditable)) return;
    e.preventDefault();
    input.focus();
    input.select();
  });
})();
