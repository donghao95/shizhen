import { ref, watch } from "vue";
import { request } from "../api/client.js";

export const directoryLabels = {
  source_dir: "源目录",
  archive_dir: "归档目录",
  trash_dir: "应用回收站目录",
};

/** The result belongs to the checked draft, never to a newer set of paths. */
export function useFolderPermissions(draft) {
  const checking = ref(false);
  const result = ref(null);
  let generation = 0;
  const paths = () => Object.fromEntries(
    Object.keys(directoryLabels).map(key => [key, String(draft[key] || "").trim()]),
  );
  watch(Object.keys(directoryLabels).map(key => () => draft[key]), () => {
    generation++;
    checking.value = false;
    result.value = null;
  }, { flush: "sync" });

  async function checkPermissions() {
    const id = ++generation;
    checking.value = true;
    result.value = null;
    try {
      const response = await request("api/check-folder-permissions", {
        method: "POST", body: JSON.stringify(paths()),
      });
      if (id !== generation) return;
      if (typeof response?.ok !== "boolean" || !Array.isArray(response.issues)) {
        throw new Error("权限检查结果异常，请重新检查");
      }
      result.value = response;
    } catch (error) {
      if (id !== generation) return;
      result.value = { ok: false, issues: [], error: error.status === 503
        ? "暂时无法连接飞牛授权服务，请稍后重新检查。"
        : error.message || "权限检查失败，请重试。" };
    } finally {
      if (id === generation) checking.value = false;
    }
  }
  return { checking, result, checkPermissions };
}
