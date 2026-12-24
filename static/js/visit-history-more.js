/* Visit History: newest first, 5 at a time, with a "Load more" button. */
(function () {
    var STEP = 5;

    function init() {
        var body = document.getElementById('pd-visit-history');
        if (!body) return;
        var panel = body.closest('.pd-visits-panel');
        var limit = STEP;

        var button = document.createElement('button');
        button.type = 'button';
        button.hidden = true;
        button.style.cssText = 'display:none;margin:14px auto 0;padding:10px 22px;' +
            'border:1px solid #c9d6ea;border-radius:10px;background:#fff;' +
            'color:#0d47a1;font:600 14px "Kumbh Sans",sans-serif;cursor:pointer;';
        panel.appendChild(button);

        function visitRows() {
            // Skips the "Select a patient" / empty-state row (a single cell).
            return Array.prototype.filter.call(body.rows, function (row) {
                return row.cells.length > 1;
            });
        }

        function dateColumn() {
            var heads = body.closest('table').tHead.rows[0].cells;
            for (var i = 0; i < heads.length; i++) {
                if (heads[i].textContent.trim().toLowerCase() === 'visit date') return i;
            }
            return -1;
        }

        function show() {
            var rows = visitRows();
            rows.forEach(function (row, i) {
                row.style.display = i < limit ? '' : 'none';
            });
            var left = rows.length - limit;
            button.hidden = left <= 0;
            button.style.display = left > 0 ? 'block' : 'none';
            button.textContent = 'Load more (' + Math.max(left, 0) + ' older)';
        }

        var observer = new MutationObserver(refresh);

        function refresh() {
            observer.disconnect();   // so our own re-ordering doesn't re-trigger
            limit = STEP;
            var col = dateColumn();
            if (col > -1) {
                visitRows()
                    .sort(function (a, b) {
                        // Dates are YYYY-MM-DD, so text order is date order.
                        return b.cells[col].textContent.trim()
                            .localeCompare(a.cells[col].textContent.trim());
                    })
                    .forEach(function (row) { body.appendChild(row); });
            }
            show();
            observer.observe(body, { childList: true });
        }

        button.addEventListener('click', function () {
            limit += STEP;
            show();
        });

        refresh();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();