/*
 * od-recordings-viewer shim. Loaded first in <head>, before any OverDrive script.
 *
 * OverDrive's page is written for the car, where it lives at the site root, so it uses
 * absolute URLs like "/api/recordings" and "/video/id/…". Behind Home Assistant ingress
 * (or any reverse proxy on a sub-path) the page lives under a prefix instead. Rather than
 * editing OverDrive's files, this wraps the browser APIs the page uses to load things and
 * puts the prefix in front of root-relative URLs.
 */
(function () {
    'use strict';
    var BASE = (window.ODV_BASE || '').replace(/\/+$/, '');

    var ORIGIN = location.origin;
    function fix(u) {
        if (!BASE || typeof u !== 'string') return u;
        // The Timeline player resolves "/hls/…" against the page before handing it to hls.js,
        // so same-origin absolute URLs get the prefix too.
        if (u.indexOf(ORIGIN + '/') === 0) return ORIGIN + fix(u.slice(ORIGIN.length));
        if (u.charAt(0) !== '/' || u.charAt(1) === '/') return u;   // only "/x", not "//host"
        if (u === BASE || u.indexOf(BASE + '/') === 0) return u;    // already prefixed
        return BASE + u;
    }
    window.ODV = { base: BASE, url: fix };

    // The search palette indexes every OverDrive page on idle; the viewer only has this one.
    // app-shell.js skips loading it when the palette already exists.
    window.OverdriveSearch = { open: function () {}, viewerStub: true };

    // OverDrive's service worker precaches the whole car UI. Never register it here: under
    // HA ingress it would claim Home Assistant's own origin.
    if (navigator.serviceWorker && navigator.serviceWorker.register) {
        navigator.serviceWorker.register = function () {
            return Promise.reject(new Error('service worker disabled in od-recordings-viewer'));
        };
    }

    // The car's pages other than Recordings aren't served here. The Timeline sends a tap on its
    // red "now" dot straight to live-view.html (location.href, no hook), so cancel that navigation
    // where the browser lets us; the server redirects it back to Recordings everywhere else.
    if (window.navigation && navigation.addEventListener) {
        navigation.addEventListener('navigate', function (e) {
            try {
                if (e.cancelable && /\/live-view\.html(?:[?#]|$)/.test(new URL(e.destination.url).pathname + '')) e.preventDefault();
            } catch (err) {}
        });
    }

    if (!BASE) return;

    var origFetch = window.fetch;
    window.fetch = function (input, init) {
        if (typeof input === 'string') input = fix(input);
        else if (input instanceof URL && input.origin === location.origin) input = fix(input.pathname) + input.search;
        else if (typeof Request !== 'undefined' && input instanceof Request && input.url !== fix(input.url)) input = new Request(fix(input.url), input);
        return origFetch.call(this, input, init);
    };

    var origOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (method, url) {
        var args = Array.prototype.slice.call(arguments);
        args[1] = fix(url);
        return origOpen.apply(this, args);
    };

    if (window.EventSource) {
        var ES = window.EventSource;
        window.EventSource = function (url, cfg) { return new ES(fix(url), cfg); };
        window.EventSource.prototype = ES.prototype;
    }

    // Element URL properties: <video src>, <img src>, <a href>, <source src>, <link href>…
    function wrapProp(proto, prop) {
        var d = proto && Object.getOwnPropertyDescriptor(proto, prop);
        if (!d || !d.set) return;
        Object.defineProperty(proto, prop, {
            configurable: true, enumerable: d.enumerable,
            get: d.get,
            set: function (v) { d.set.call(this, fix(v)); }
        });
    }
    [[HTMLMediaElement, 'src'], [HTMLImageElement, 'src'], [HTMLSourceElement, 'src'],
     [HTMLScriptElement, 'src'], [HTMLAnchorElement, 'href'], [HTMLLinkElement, 'href'],
     [HTMLIFrameElement, 'src'], [HTMLMediaElement, 'poster'], [HTMLVideoElement, 'poster']]
        .forEach(function (p) { if (p[0]) wrapProp(p[0].prototype, p[1]); });

    var origSetAttr = Element.prototype.setAttribute;
    Element.prototype.setAttribute = function (name, value) {
        var n = String(name).toLowerCase();
        if (n === 'src' || n === 'href' || n === 'poster' || n === 'action') value = fix(value);
        return origSetAttr.call(this, name, value);
    };

    var origWinOpen = window.open;
    window.open = function (url) {
        var args = Array.prototype.slice.call(arguments);
        args[0] = fix(url);
        return origWinOpen.apply(window, args);
    };

    // innerHTML templates with src="/…" are fixed up as they land in the DOM.
    new MutationObserver(function (muts) {
        muts.forEach(function (m) {
            m.addedNodes.forEach(function (n) {
                if (n.nodeType !== 1) return;
                var els = [n].concat(Array.prototype.slice.call(n.querySelectorAll('[src^="/"],[href^="/"],[poster^="/"]')));
                els.forEach(function (el) {
                    ['src', 'href', 'poster'].forEach(function (a) {
                        var v = el.getAttribute && el.getAttribute(a);
                        if (v && v !== fix(v)) origSetAttr.call(el, a, fix(v));
                    });
                });
            });
        });
    }).observe(document.documentElement, { childList: true, subtree: true });
})();
