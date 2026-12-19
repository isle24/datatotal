import { defineAsyncComponent, h } from "vue";

function view(load, loadingClass) {
  return defineAsyncComponent({
    loader: load,
    loadingComponent: () => h("div", { class: loadingClass, role: "status", "aria-label": "加载中" }),
    errorComponent: () => h("div", { class: "empty", role: "alert" }, [
      "页面资源未加载，请检查网络或重新加载。",
      h("button", { type: "button", onClick: () => location.reload() }, "重新加载"),
    ]),
  });
}

export const TrafficChart = view(() => import("../desktop/TrafficChart.vue"), "ds-chart skeleton");
export const NavigationView = view(() => import("./NavigationView.vue"), "skeleton skeleton-service");
