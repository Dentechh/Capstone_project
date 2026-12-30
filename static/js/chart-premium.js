/* Premium chart styling. Load right after chart.umd.min.js. Remove the <script> to undo. */
(function () {
    if (!window.Chart) return;
    var dark = function () { return document.body.classList.contains('dark-mode'); };
    var NAVY = ['#0a2a5e', '#0a2a5e'], GOLD = ['#c9a227', '#c9a227'],
        SKY = ['#6fa0e8', '#6fa0e8'];
    var REVENUE = /revenue|income/i;

    var d = Chart.defaults;
    d.font.family = "'Source Sans 3', system-ui, sans-serif";
    d.font.weight = '600';
    d.plugins.legend.labels.usePointStyle = true;
    d.plugins.legend.labels.padding = 18;
    Object.assign(d.plugins.tooltip, {
        backgroundColor: '#061a3d', titleColor: '#f3d77a', bodyColor: '#fff',
        borderColor: '#c9a227', borderWidth: 1, cornerRadius: 10, padding: 12
    });

    /* Top-to-bottom (or left-to-right) gradient fill */
    function fill(pair, horizontal) {
        return function (ctx) {
            var c = ctx.chart, a = c.chartArea;
            if (!a) return pair[1];
            var g = horizontal
                ? c.ctx.createLinearGradient(a.right, 0, a.left, 0)
                : c.ctx.createLinearGradient(0, a.top, 0, a.bottom);
            g.addColorStop(0, pair[0]);
            g.addColorStop(1, pair[1]);
            return g;
        };
    }

    Chart.register({
        id: 'capPremium',
        beforeUpdate: function (chart) {
            var id = chart.canvas.id, type = chart.config.type;
            var horizontal = chart.config.options && chart.config.options.indexAxis === 'y';
            var base = dark() ? SKY : NAVY;

            chart.data.datasets.forEach(function (ds, i) {
                var kind = ds.type || type;
                if (kind === 'doughnut' || kind === 'pie') {
                    if (id === 'statusDonut') {
                        ds.backgroundColor = (chart.data.labels || []).map(function (label) {
                            return /pending/i.test(label) ? GOLD[1]
                                : /registered/i.test(label) ? '#14a38b' : base[0];
                        });
                    }
                    ds.borderWidth = 3;
                    ds.borderColor = dark() ? '#121a2a' : '#fff';
                    ds.hoverOffset = 8;
                } else if (kind === 'bar') {
                    ds.borderRadius = 8;
                    ds.maxBarThickness = 46;
                    ds.borderWidth = 0;
                    if (id === 'urgencyBar') return; /* keep the urgency colors */
                    var gold = i % 2 === 1 || REVENUE.test(id);
                    ds.backgroundColor = fill(gold ? GOLD : base, horizontal);
                    ds.hoverBackgroundColor = gold ? GOLD[1] : base[0];
                } else if (kind === 'line') {
                    var color = i % 2 ? GOLD[1] : base[0];
                    ds.borderColor = color;
                    ds.borderWidth = 3;
                    ds.tension = 0.3;
                    ds.cubicInterpolationMode = 'monotone';
                    ds.pointBackgroundColor = '#fff';
                    ds.pointBorderColor = color;
                    ds.pointBorderWidth = 2;
                    ds.pointRadius = 4;
                    ds.pointHoverRadius = 6;
                    ds.backgroundColor = fill(i % 2
                        ? ['rgba(201,162,39,.30)', 'rgba(201,162,39,0)']
                        : ['rgba(30,91,184,.28)', 'rgba(30,91,184,0)']);
                }
            });
        }
    });
})();