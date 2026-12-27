const test = require('node:test');
const assert = require('node:assert/strict');
const {parse, order} = require('../static/case-timeline.js');

function rows(text, format = 'txt') {
  return [...parse(text, format)].map((e, index) => ({...e, index}));
}

test('OpenSearch CSV keeps multiline fields, commas, quotes and original timestamps', () => {
  const events = rows('\uFEFF"message","@timestamp"\r\n"one, ""two""\r\nthree","Sep 8, 2026 @ 09:12:03.125"\r\n' +
    '"<b>raw</b>","2026-09-08T09:12:04.007+03:00"\r\n', 'csv');
  assert.equal(events.length, 2);
  assert.match(events[0].text, /one, "two"\nthree/);
  assert.match(events[0].text, /Sep 8, 2026 @ 09:12:03.125/);
  assert.equal(order(events)[0].stamp, '2026-09-08T06:12:04.007000000');
  assert.match(events[0].text, /<b>raw<\/b>/);
  assert.equal(events[1].stamp, '');
  assert.equal(order(events, '3')[0].stamp, '2026-09-08T06:12:03.125000000');
  assert.equal(events[1].stamp, '2026-09-08T06:12:04.007000000');
  assert.equal(order(events)[1].stamp, '');
});

test('plain text without zone needs explicit offset, including UTC and date rollover', () => {
  const events = rows('08.09.2026 01:00:00 first\n2026-09-08 01:00:00.001 next\nmissing\n[2026-09-07T21:00:00Z] explicit');
  assert.deepEqual(order(events).map(e => e.index), [3,0,1,2]);
  assert.deepEqual(order(events, '5').map(e => e.index), [0,1,3,2]);
  assert.equal(events[0].stamp, '2026-09-07T20:00:00.000000000');
  assert.equal(order(events, '0')[2].stamp, '2026-09-08T01:00:00.001000000');
  assert.equal(order(events, '-4')[1].stamp, '2026-09-08T05:00:00.000000000');
});

test('JSON, OpenSearch hits and JSONL sort stably across inputs with nanoseconds', () => {
  const events = [
    ...parse('[{"timestamp":"2026-09-08T12:00:00.000000002Z"}]'),
    ...parse('{"hits":{"hits":[{"_source":{"@timestamp":"2026-09-08T14:00:00.000000001+0200"}}]}}'),
    ...parse('{"time":"2026-09-08T12:00:00.000000001Z"}\n{"message":"unknown"}')
  ].map((e, index) => ({...e, index}));
  assert.deepEqual(order(events).map(e => e.index), [1,2,0,3]);
});

test('CSV dates are tied to the named column only, invalid dates stay unknown', () => {
  const events = rows('message;timestamp\n2026-01-01T10:00:00Z;2026-02-29T10:00:00Z\nvalid;2024-02-29T10:00:00Z', 'csv');
  assert.deepEqual(order(events, '0').map(e => e.index), [1,0]);
  assert.ok(!events[1].stamp);
  assert.throws(() => rows('message,@timestamp\n"broken,2026-01-01T12:00:00Z', 'csv'), /csv/);
});

test('OpenSearch logDate interleaves files, preserves ties, extracts operation and message', () => {
  const csv = '\uFEFF"logDate","operation_id","response.total"\r\n' +
    '"08 Sep, 2026 @ 00:01:02.113","ListThings",0\r\n' +
    '"08 Sep, 2026 @ 00:01:02.111","GetThing",3\r\n';
  const events = [
    ...parse(csv, 'csv'),
    ...parse('logDate;event_type;message\n08 Sep, 2026 @ 00:01:02.111;Test;"a, ""b""\nc"'),
    ...parse('logDate,message\n"08 Sep, 2026 @ 00:01:02.112",accepted', 'csv'),
    ...parse('{"logDate":"08 Sep, 2026 @ 00:01:02.111+03:00","operation_id":"Other"}'),
    ...parse('unknown')
  ].map((e, index) => ({...e, index}));
  assert.equal(events.length, 6);
  assert.equal(events[0].operation, 'ListThings');
  assert.match(events[0].summary, /Всего 0/);
  assert.equal(events[2].operation, 'Test');
  assert.equal(events[2].summary, 'a, "b"\nc');
  assert.equal(events[3].summary, 'accepted');
  assert.deepEqual(order(events).map(e => e.index), [4,1,2,3,0,5]);
  assert.deepEqual(order(events, '3').map(e => e.index), [1,2,4,3,0,5]);
  assert.equal(events[0].stamp, '2026-09-07T21:01:02.111000000');
  assert.deepEqual(order(events).map(e => e.index), [4,1,2,3,0,5]);
});

test('logDate preserves millisecond ordering across multiple pages of descending input', () => {
  const header = 'logDate,message\n';
  const csv = Array.from({length: 150}, (_, i) =>
    '"31 Dec, 2026 @ 23:59:59.' + (999 - i) + '",event-' + i).join('\n');
  const events = rows(header + csv, 'csv');
  assert.equal(events.length, 150);
  assert.deepEqual(order(events).map(e => e.index), Array.from({length: 150}, (_, i) => 149-i));
  assert.equal(order(events, '-1')[0].stamp, '2027-01-01T00:59:59.850000000');
});
