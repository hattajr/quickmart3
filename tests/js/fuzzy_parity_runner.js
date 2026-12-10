// Reads {items, queries, cutoff, limit} as JSON on stdin; prints one ranked id list per query.
const QMFuzzy = require('../../app/static/js/fuzzy.js');

let raw = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => (raw += chunk));
process.stdin.on('end', () => {
  const { items, queries, cutoff, limit } = JSON.parse(raw);
  const ranked = queries.map((query) => QMFuzzy.extract(query, items, cutoff, limit));
  process.stdout.write(JSON.stringify(ranked));
});
