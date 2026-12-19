package collector

import (
	"testing"
	"time"
)

func TestProcessTotalsSnapshotIsDetached(t *testing.T) {
	a := NewAggregator()
	a.ProcessTotals["demo"] = &Counter{TxBytes: 100, FirstSeen: 1}
	data := a.ProcessTotalsSnapshot()
	a.ProcessTotals["demo"].Add("tx", 50, 1)
	if data["demo"].TxBytes != 100 || a.ProcessTotalsSnapshot()["demo"].TxBytes != 150 {
		t.Fatal("export must snapshot every counter without sharing mutable values")
	}
}

func TestConnectionEntriesFiltersSortsAndPaginates(t *testing.T) {
	agg := NewAggregator()
	nowMs := nowUnixMillis()
	agg.ConnTotals["eth1|wan|tcp|192.168.3.56:50000|8.8.8.8:443|"+ProcessKeyFor(ProcInfo{PID: 1, Name: "xunlei"}, ContainerInfo{}, false)] = &Counter{
		RxBytes: 9000, TxBytes: 1000, FirstSeen: nowMs - 1000, LastSeen: nowMs,
	}
	agg.ConnTotals["eth1|lan|tcp|192.168.3.56:50001|192.168.3.1:80|"+ProcessKeyFor(ProcInfo{PID: 2, Name: "router"}, ContainerInfo{}, false)] = &Counter{
		RxBytes: 2000, TxBytes: 1000, FirstSeen: nowMs - 1000, LastSeen: nowMs,
	}
	agg.ConnTotals["eth2|wan|udp|192.168.3.56:6881|1.1.1.1:6881|"+ProcessKeyFor(ProcInfo{PID: 3, Name: "qbittorrent"}, ContainerInfo{}, false)] = &Counter{
		RxBytes: 100, TxBytes: 50000, FirstSeen: nowMs - 1000, LastSeen: nowMs,
	}

	rows, page, summary := agg.ConnectionEntries(120, 1, 0, ConnectionFilters{Scope: "wan", Direction: "tx", Owner: "qbittorrent"})
	if page.Total != 1 || page.Pages != 1 || page.Limit != 1 || page.Offset != 0 {
		t.Fatalf("page = %+v, want one filtered result", page)
	}
	if summary.Total != 1 || summary.WAN != 1 || summary.LAN != 0 {
		t.Fatalf("summary = %+v, want one wan result", summary)
	}
	if len(rows) != 1 {
		t.Fatalf("len(rows) = %d, want 1", len(rows))
	}
	if rows[0].Process["name"] != "qbittorrent" {
		t.Fatalf("owner = %v, want qbittorrent", rows[0].Process["name"])
	}
	if rows[0].TxBytes != 50000 {
		t.Fatalf("TxBytes = %d, want largest tx row", rows[0].TxBytes)
	}
}

func TestConnectionEntriesReturnsEmptySliceAndPagination(t *testing.T) {
	agg := NewAggregator()
	rows, page, summary := agg.ConnectionEntries(120, 20, 0, ConnectionFilters{Scope: "wan"})
	if rows == nil {
		t.Fatal("rows is nil, want empty slice")
	}
	if len(rows) != 0 {
		t.Fatalf("len(rows) = %d, want 0", len(rows))
	}
	if page.Total != 0 || page.Pages != 1 {
		t.Fatalf("page = %+v, want empty first page", page)
	}
	if summary.Total != 0 || summary.WAN != 0 || summary.LAN != 0 {
		t.Fatalf("summary = %+v, want zero summary", summary)
	}
}

func TestRecordConnectionUsesEndpointOnce(t *testing.T) {
	agg := NewAggregator()
	agg.Record(PacketEvent{
		Timestamp: nowUnixMillis(),
		Iface:     "eth0",
		Scope:     "wan",
		Direction: "tx",
		Proto:     "tcp",
		SrcIP:     "192.168.3.56",
		DstIP:     "8.8.8.8",
		Src:       "192.168.3.56:50000",
		Dst:       "8.8.8.8:443",
		Sport:     50000,
		Dport:     443,
		Size:      1000,
		Process:   map[string]interface{}{"pid": 1, "name": "xunlei"},
		Weight:    1,
	})

	rows, _, _ := agg.ConnectionEntries(120, 20, 0, ConnectionFilters{})
	if len(rows) != 1 {
		t.Fatalf("len(rows) = %d, want 1", len(rows))
	}
	if rows[0].Source != "192.168.3.56:50000" {
		t.Fatalf("Source = %q, want endpoint once", rows[0].Source)
	}
	if rows[0].Dest != "8.8.8.8:443" {
		t.Fatalf("Dest = %q, want endpoint once", rows[0].Dest)
	}
}

func nowUnixMillis() int64 {
	return time.Now().UnixMilli()
}

func TestResumePreservesStageAndSkipsPausedPackets(t *testing.T) {
	a := NewAggregator()
	event := PacketEvent{Timestamp: time.Now().UnixMilli(), Iface: "eth0", Scope: "wan", Direction: "tx", Size: 123, Weight: 1}
	a.StartStage()
	a.Record(event)
	a.StopStage()
	a.Record(event)
	active, started, data := a.StageSnapshot()
	if active || started <= 0 || data["eth0"]["wan"].TxBytes != 123 {
		t.Fatalf("unexpected paused stage: %+v", data)
	}
	a.ResumeStage()
	a.Record(event)
	active, resumed, data := a.StageSnapshot()
	if !active || resumed != started || data["eth0"]["wan"].TxBytes != 246 {
		t.Fatalf("resume lost stage counters: %+v", data)
	}
	a.ResetStage(false)
	active, _, data = a.StageSnapshot()
	if active || len(data) != 0 {
		t.Fatal("reset must respect disabled auto-start")
	}
}

func TestRankMergesBeforeLimitAndReturnsDeterministicTies(t *testing.T) {
	a := NewAggregator()
	first := ProcessKeyFor(ProcInfo{PID: 100, Name: "one"}, ContainerInfo{}, false)
	second := ProcessKeyFor(ProcInfo{PID: 200, Name: "two"}, ContainerInfo{}, false)
	third := ProcessKeyFor(ProcInfo{PID: 300, Name: "three"}, ContainerInfo{}, false)
	a.ProcessRecent[1] = map[string]*Counter{first: {RxBytes: 16, FirstSeen: 1100, LastSeen: 1900}, second: {RxBytes: 30, FirstSeen: 1000}, third: {RxBytes: 30, FirstSeen: 1000}}
	a.ProcessRecent[2] = map[string]*Counter{first: {TxBytes: 24, FirstSeen: 2000, LastSeen: 2850}}
	a.ProcessRecent[3] = map[string]*Counter{third: {TxBytes: 123}}
	tieWinner := ParseProcessKey(min(second, third)).PID
	for i := 0; i < 30; i++ {
		rows := a.ProcessRankFromEvents(1, 2, 2)
		if len(rows) != 2 || rows[0].PID != 100 || rows[0].TotalBytes != 40 || rows[0].DurationSeconds != 1.75 || rows[1].PID != tieWinner {
			t.Fatalf("unexpected rank: %+v", rows)
		}
	}
}

func TestConnectionPagingStableOnTiesAndOwnerFilterBeforeLimit(t *testing.T) {
	a := NewAggregator()
	now := time.Now().UnixMilli()
	for _, host := range []string{"a", "b", "c", "d"} {
		name := "demo"
		if host == "a" {
			name = "other"
		}
		key := ProcessKeyFor(ProcInfo{PID: 1, Name: name}, ContainerInfo{}, true)
		a.ConnTotals["eth0|wan|tcp|"+host+"|d|"+key] = &Counter{TxBytes: 100, FirstSeen: now - 4000, LastSeen: now}
	}
	for i := 0; i < 30; i++ {
		items, page, summary := a.ConnectionEntries(120, 1, 1, ConnectionFilters{Scope: "wan", Owner: "DEMO", MinDuration: 4})
		if len(items) != 1 || items[0].Source != "c" || items[0].Process["name"] != "demo" || page.Total != 3 || page.Pages != 3 || summary.WAN != 3 {
			t.Fatalf("unstable selection: %+v %+v", items, page)
		}
	}
}

func TestTrimKeepsNewestCounters(t *testing.T) {
	items := map[string]*Counter{"a": {LastSeen: 2}, "b": {LastSeen: 5}, "c": {LastSeen: 1}, "d": {LastSeen: 4}}
	trimByLastSeen(items, 2)
	if len(items) != 2 || items["b"] == nil || items["d"] == nil {
		t.Fatal("only the oldest entries should be removed")
	}
}

func TestConnectionSearchIncludesProcessAndContainerMetadata(t *testing.T) {
	a := NewAggregator()
	now := time.Now().UnixMilli()
	key := ProcessKeyFor(ProcInfo{PID: 2147, Name: "main", Cmdline: "worker"}, ContainerInfo{Name: "MediaSvc", Image: "isle/demo", Label: "媒体服务"}, true)
	a.ConnTotals["eth0|wan|tcp|s|d|"+key] = &Counter{RxBytes: 100, FirstSeen: now - 900, LastSeen: now}
	for _, value := range []string{"Main", "Worker", "2147", "mediaSVC", "demo", "媒体服务"} {
		rows, page, _ := a.ConnectionEntries(120, 10, 0, ConnectionFilters{Owner: value})
		if page.Total != 1 || len(rows) != 1 {
			t.Errorf("no match for %s", value)
		}
	}
}
