/*
 * od-recordings-viewer overlay. Loaded last, after OverDrive's own scripts.
 * Everything that changes OverDrive's page for the viewer lives here (and in
 * overlay.css), so updating to a newer OverDrive web UI never needs a merge.
 */
(function () {
    'use strict';
    document.documentElement.classList.add('odv');

    // Framed (Home Assistant ingress): HA's own bar already titles the page on a phone, so
    // overlay.css drops OverDrive's phone bar. Its theme picker then docks in the
    // "All Recordings" row (theme.js docks into the first visible [data-theme-dock]);
    // this runs before DOMContentLoaded, where theme.js mounts the picker.
    var framed = false;
    try { framed = window.self !== window.top; } catch (e) { framed = true; }
    if (framed) {
        document.documentElement.classList.add('odv-framed');
        var dock = document.querySelector('.recordings-header');
        if (dock) dock.setAttribute('data-theme-dock', '');
    }

    // The viewer has no car login; the host (HA ingress, a proxy, the LAN) is the gate.
    if (window.Auth) {
        window.Auth.isAuthenticated = function () { return true; };
        window.Auth.requireAuth = function () { return true; };
    }

    // Read-only: if anything still reaches a delete path, say so instead of failing oddly.
    var ev = window.BYD && window.BYD.events;
    if (ev) {
        ['deleteRecording', 'batchDelete', 'enterSelectMode'].forEach(function (fn) {
            if (typeof ev[fn] === 'function') {
                ev[fn] = function () {
                    var core = window.BYD.core;
                    if (core && core.toast) core.toast('This viewer is read-only.', 'info');
                };
            }
        });
    }

    // Page size follows the grid's column count, so a page fills whole rows. OverDrive asks
    // for 12 clips (BYD.events.pageSize); with 5 columns that leaves 2 on the last row. Use
    // the smallest multiple of the column count that is at least 12. The count is read from
    // the rendered grid (its resolved track list), so it follows OverDrive's own CSS.
    // It is re-read just before every list fetch (the page is still settling when this runs,
    // so the first fetch must look again), and when the grid is resized.
    var grid = document.getElementById('recordingsList');
    if (ev && grid && typeof ev.loadRecordings === 'function' && ev.pageSize > 0) {
        var BASE_PAGE = ev.pageSize, cols = 0, timer = null;
        var gridColumns = function () {
            if (!grid.offsetWidth) return 0;                          // hidden (Timeline, modal)
            var t = getComputedStyle(grid).gridTemplateColumns || '';
            if (!t || t === 'none' || t.indexOf('(') >= 0) return 0;  // not laid out as a grid
            return t.trim().split(/\s+/).length;
        };
        // Adopt the current column count. Keeps the place: the new page is the one holding
        // the first clip of the current one. True when the page size changed.
        var sync = function () {
            var c = gridColumns();
            if (!c || c === cols) return false;
            cols = c;
            var size = Math.min(200, Math.ceil(BASE_PAGE / c) * c);
            if (size === ev.pageSize) return false;
            var first = (Math.max(1, ev.currentPage || 1) - 1) * ev.pageSize;
            ev.pageSize = size;
            ev.currentPage = Math.floor(first / size) + 1;
            return true;
        };
        sync();
        var load = ev.loadRecordings;
        ev.loadRecordings = function () { sync(); return load.apply(this, arguments); };
        if (window.ResizeObserver) {
            new ResizeObserver(function () {
                clearTimeout(timer);
                timer = setTimeout(function () {
                    // Before the first fetch (no _listSeq yet) the wrapper picks it up.
                    if (sync() && ev._listSeq) ev.loadRecordings();
                }, 200);
            }).observe(grid);
        }
    }

    // Credit where it's due: this page is OverDrive's.
    // It goes at the end of OverDrive's .events-container, which already has a min-height of
    // the viewport: the line then sits in space the page reserves anyway, instead of under it
    // (where it made a short list scroll).
    function credit() {
        var main = document.querySelector('.events-container') || document.querySelector('.main-content');
        if (!main || main.querySelector('.odv-credit')) return;
        var d = document.createElement('div');
        d.className = 'odv-credit';
        d.innerHTML = 'Recordings page from <a href="https://github.com/yash-srivastava/Overdrive-release" ' +
            'target="_blank" rel="noopener">OverDrive</a> by Yash Srivastava (MIT), ' +
            'served from your SafeKeep footage by od-recordings-viewer. Not an official OverDrive product.';
        main.appendChild(d);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', credit);
    else credit();
})();
