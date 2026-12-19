package collector

import (
	"strconv"
	"testing"
	"time"
)

func BenchmarkRecord(b *testing.B) {
	a := NewAggregator()
	event := PacketEvent{Timestamp: time.Now().UnixMilli(), Iface: "eth0", Scope: "wan", Direction: "rx", Proto: "tcp",
		Src: "example:443", Dst: "local:123", Sport: 443, Dport: 123, Size: 1280, Weight: 1,
		Process: map[string]interface{}{"pid": 123, "name": "demo", "cmdline": "demo"}}
	b.ReportAllocs()
	for b.Loop() {
		a.Record(event)
	}
}

func BenchmarkConnectionPage(b *testing.B) {
	a := NewAggregator()
	now := time.Now().UnixMilli()
	for i := 0; i < 10000; i++ {
		key := ProcessKeyFor(ProcInfo{PID: i % 30, Name: "demo"}, ContainerInfo{}, true)
		a.ConnTotals["eth0|wan|tcp|src:"+strconv.Itoa(i)+"|dst:443|"+key] = &Counter{TxBytes: int64(i), FirstSeen: now - 1000, LastSeen: now}
	}
	b.ReportAllocs()
	for b.Loop() {
		a.ConnectionEntries(120, 80, 0, ConnectionFilters{Scope: "wan"})
	}
}

func BenchmarkProcessRanking(b *testing.B) {
	a := NewAggregator()
	a.ProcessRecent[1] = make(map[string]*Counter)
	for i := 0; i < 2048; i++ {
		key := ProcessKeyFor(ProcInfo{PID: i, Name: "demo"}, ContainerInfo{}, false)
		a.ProcessRecent[1][key] = &Counter{RxBytes: int64(i), FirstSeen: 1000, LastSeen: 1100}
	}
	b.ReportAllocs()
	for b.Loop() {
		a.ProcessRankFromEvents(0, 30, 30)
	}
}

func BenchmarkTrimConnections(b *testing.B) {
	b.ReportAllocs()
	for b.Loop() {
		b.StopTimer()
		items := make(map[string]*Counter, 15000)
		for i := 0; i < 15000; i++ {
			items[strconv.Itoa(i)] = &Counter{LastSeen: int64(i)}
		}
		b.StartTimer()
		trimByLastSeen(items, 10000)
	}
}
