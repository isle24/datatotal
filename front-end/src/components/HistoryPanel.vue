<template>
  <section class="card history-panel" :aria-busy="loading">
    <div class="card-head">
      <div>
        <h3>历史统计</h3>
        <p>{{ granularity }}<span v-if="buckets.length"> · {{ buckets.length }} 条记录</span></p>
      </div>
      <div class="card-actions">
        <div class="segmented spring-segments history-period" role="group" aria-label="历史统计范围"
          :style="{ '--segment-count': periods.length, '--segment-index': periodIndex }">
          <button v-for="item in periods" :key="item.key" type="button" :aria-pressed="period === item.key"
            :class="{ active: period === item.key }" @click="emit('refresh', item.key)">{{ item.label }}</button>
        </div>
      </div>
    </div>
    <div v-if="error" class="history-error" role="alert">
      <span>{{ error }}{{ buckets.length ? '，保留上次结果' : '' }}</span>
      <button type="button" :disabled="loading" @click="emit('refresh', period)">重试</button>
    </div>
    <template v-if="buckets.length">
      <div class="history-tools">
        <div class="segmented spring-segments" role="group" aria-label="历史展示方式"
          :style="{ '--segment-count': 2, '--segment-index': detail ? 1 : 0 }">
          <button type="button" :aria-pressed="!detail" :class="{active: !detail}" @click="detail = false"><ChartLine :size="16" />趋势</button>
          <button type="button" :aria-pressed="detail" :class="{active: detail}" @click="detail = true"><TableProperties :size="16" />明细</button>
        </div>
        <div class="history-actions">
          <button type="button" :disabled="exporting" @click="download"><Download :size="16" />导出 CSV</button>
          <button type="button" :disabled="aiLoading" @click="emit('analyze')"><Sparkles :size="16" />AI 分析</button>
        </div>
      </div>
      <div class="history-metrics" role="group" :aria-label="detail ? '流量合计' : '选择趋势曲线'">
        <component :is="detail ? 'div' : 'button'" v-for="(item, index) in trafficSeries" :key="item.label"
          :type="detail ? undefined : 'button'" :style="{ '--series': item.color }"
          :aria-pressed="detail ? undefined : visible[index]" :class="{ muted: !detail && !visible[index] }"
          :title="detail ? undefined : '点击显示或隐藏曲线'" @click="toggle(index)">
          <span><i></i>{{ item.label }}</span>
          <strong>{{ formatBytes(totals[index]) }}</strong>
        </component>
      </div>
      <div v-if="detail" class="history-table">
        <table aria-label="流量明细">
          <thead><tr><th scope="col">时间</th><th v-for="item in trafficSeries" :key="item.label" scope="col">{{ item.label }}</th></tr></thead>
          <tbody>
            <tr v-for="bucket in buckets" :key="bucket.timestamp">
              <th scope="row">{{ bucket.label }}</th>
              <td v-for="(value, index) in historyRow(bucket)" :key="index" :title="value + ' 字节'">
                <small>{{ trafficSeries[index].label }}</small>{{ formatBytes(value) }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <TrafficChart v-else class="history-chart" :buckets="buckets" :visible-series="visible"
        :dark="dark" :format-bytes="formatBytes" label="公网和内网历史流量趋势" />
      <div class="history-caption">
        <span v-if="!detail">点击上方指标切换曲线</span>
        <span>{{ loading ? '正在更新…' : '更新于 ' + updated + ' · 每 30 秒刷新' }}</span>
      </div>
    </template>
    <div v-else-if="!error" class="history-empty" role="status">
      <History :size="30" aria-hidden="true" />
      <strong>{{ loading ? "正在读取流量记录…" : "此时间段暂无记录" }}</strong>
      <span v-if="!loading">只显示已保存的数据。可切换统计范围，或等待下次自动刷新。</span>
    </div>
  </section>
</template>

<script setup>
import { computed, ref } from "vue";
import { ChartLine, Download, History, Sparkles, TableProperties } from "@lucide/vue";
import { TrafficChart } from "./async-views.js";
import { historyCsv, historyRow, trafficSeries } from "../utils/history.js";

const props = defineProps({
  period: String, data: Object, loading: Boolean, updated: String, error: String,
  dark: Boolean, aiLoading: Boolean, formatBytes: Function, saveCsv: Function,
});
const emit = defineEmits(["refresh", "analyze", "message"]);
const periods = [
  { key: "day", label: "今日", by: "小时" },
  { key: "week", label: "本周", by: "天" },
  { key: "month", label: "本月", by: "天" },
  { key: "year", label: "今年", by: "月" },
];
const periodIndex = computed(() => periods.findIndex(item => item.key === props.period));
const granularity = computed(() => "按" + periods[periodIndex.value].by + "汇总");
const buckets = computed(() => props.data?.buckets || []);
const totals = computed(() => historyRow(props.data?.totals || {}));
const visible = ref(trafficSeries.map(() => true));
const detail = ref(false);
const exporting = ref(false);

function toggle(index) {
  if (detail.value) return;
  const next = visible.value.map((active, i) => i === index ? !active : active);
  visible.value = next.some(Boolean) ? next : next.map(() => true);
}

async function download() {
  exporting.value = true;
  try {
    const saved = await props.saveCsv(historyCsv(buckets.value), props.period);
    if (saved) emit("message", "流量明细已导出");
  } catch (error) {
    emit("message", error.message || String(error));
  } finally {
    exporting.value = false;
  }
}
</script>
