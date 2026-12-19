export const trafficSeries = [
  { label: "公网下行", scope: "wan", direction: "rxBytes", color: "var(--rx-color)" },
  { label: "公网上行", scope: "wan", direction: "txBytes", color: "var(--tx-color)" },
  { label: "内网下行", scope: "lan", direction: "rxBytes", color: "var(--violet)" },
  { label: "内网上行", scope: "lan", direction: "txBytes", color: "var(--history-orange)" },
];

export function historyRow(bucket) {
  return trafficSeries.map(({ scope, direction }) => bucket[scope]?.[direction] ?? 0);
}

// Only server calendar labels and unsigned byte counts may become spreadsheet cells.
export function historyCsv(buckets) {
  const rows = buckets.map(bucket => {
    const { label, timestamp } = bucket;
    if (!/^(?:\d{2}:\d{2}|\d{2,4}-\d{2})$/.test(label)) throw new Error("历史时间格式无效");
    return [label, ...[timestamp, ...historyRow(bucket)].map(unsigned)].join(",");
  });
  return csv(["时间", "首个采样时间戳(秒)", ...trafficSeries.map(s => s.label + "(字节)")], rows);
}

export function localHistoryCsv(points) {
  const rows = points.map(p => [
    new Date(unsigned(p.timestamp) * 1000).toISOString(),
    unsigned(p.rx_bytes), unsigned(p.tx_bytes),
  ].join(","));
  return csv(["时间", "下行(字节)", "上行(字节)"], rows);
}

function unsigned(value) {
  if (!Number.isSafeInteger(value) || value < 0) throw new Error("历史记录数值无效");
  return value;
}
function csv(head, rows) {
  return "\uFEFF" + [head.join(","), ...rows, ""].join("\r\n");
}
