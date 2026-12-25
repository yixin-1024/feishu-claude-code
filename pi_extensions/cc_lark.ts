// cc-lark 每轮挂给 pi 的扩展（pi_runner 用 -e 加载），只活在这一个 pi 进程里，不落盘。
//
// 1) 模型表：CC_LARK_PI_PROVIDER = [{"provider": "google", "config": {...models}}, ...]
//    （老格式是单个对象，也认）。registerProvider 带 models 会把 Google 的模型表整张换掉——
//    pi 在 bot 里只接 pi_runner.PI_GEMINI_MODELS 那几款 Gemini（Gemini 4 全家 + 3.8 Flash）。
//    pi 自带的表里没有 Neon / Hydrogen / Carbon，不补的话它们会照抄 Argon 的价格和推理档位。
//    xhighModels（Neon / Hydrogen）：pi 的 Google 适配层只放行 minimal/low/medium/high，
//    模型表里 xhigh 映射成 high；会话档位是 xhigh 时，这里在请求发出前改写成 XHIGH。
//    本机配了本地模型（PI_LOCAL_MODELS）时数组里还有一个 OpenAI 兼容的 provider（默认 ollama）。
//    extraBody（PI_LOCAL_EXTRA_BODY）：这个 provider 的每个请求发出前并进请求体顶层，
//    比如 Venice 的 {"venice_parameters": {"include_venice_system_prompt": false}}。
//
// 2) cc-lark 运行时 MCP：pi 没有 --mcp-config，全局 ~/.pi/agent/mcp.json 又是所有会话共用的，
//    并发话题的 CC_LARK_* 各不相同，写进去会串。pi_runner 把本轮配置（Claude `--mcp-config`
//    同款 JSON：{"mcpServers": {...}}）放进 CC_LARK_PI_MCP_CONFIG，这里逐个 registerMcpServer。
//    exposure 用 direct：cc-lark 只有十几个工具，直接声明给模型，不用先 tool_search。
//
// 3) 独立空间（隔离工作区，见 workspace_isolation.py）：CC_LARK_ISOLATED_ROOT 非空时，每次工具调用前
//    同步跑 isolation_guard.py（Claude 钩子同款输入，tool_name 加 "pi:" 前缀），退出码非 0 就拦下，
//    stderr 当原因回给模型。脚本缺失 / 跑不起来一律拦（fail closed）。
import { spawnSync } from "node:child_process";

function readJson(name: string): any {
  const raw = process.env[name];
  if (!raw) return undefined;
  try {
    return JSON.parse(raw);
  } catch (err) {
    console.error(`[cc-lark] ${name} 不是合法 JSON: ${err}`);
    return undefined;
  }
}

export default function (pi: any) {
  const raw = readJson("CC_LARK_PI_PROVIDER");
  const providers: any[] = Array.isArray(raw) ? raw : raw ? [raw] : [];
  for (const provider of providers) {
    if (!provider || !provider.provider || !provider.config) continue;
    try {
      pi.registerProvider(provider.provider, provider.config);
    } catch (err) {
      console.error(`[cc-lark] 注册模型表 ${provider.provider} 失败: ${err}`);
    }
    const extraBody = provider.extraBody;
    if (extraBody && typeof extraBody === "object" && !Array.isArray(extraBody)) {
      pi.on("before_provider_request", (event: any, ctx: any) => {
        const model = ctx && ctx.model;
        if (!model || model.provider !== provider.provider) return undefined;
        const payload = event && event.payload;
        if (!payload || typeof payload !== "object") return undefined;
        return { ...payload, ...extraBody };
      });
    }
    const reminder = typeof provider.progressReminder === "string" ? provider.progressReminder : "";
    if (reminder) {
      // 工具结果末尾补一句提醒，只改发出去的请求，不进会话文件。最后一条总是带；更早的只在模型当时照做
      // （下一条写了正文）时保留。别改成每条都带：12-26 实测历史里全是「提醒了也没照做」，模型就跟着不写
      // （19 步只写 1 步）。提示缓存不受影响：6 万 token 的对话里，最坏情况每步多算约 50 token。
      // 压缩上下文的请求不带工具，不补。
      const hasText = (content: any) =>
        typeof content === "string"
          ? content.trim() !== ""
          : Array.isArray(content) && content.some((b: any) => b && b.type === "text" && String(b.text || "").trim());
      pi.on("before_provider_request", (event: any, ctx: any) => {
        const model = ctx && ctx.model;
        if (!model || model.provider !== provider.provider) return undefined;
        const payload = event && event.payload;
        if (!payload || !Array.isArray(payload.tools) || !payload.tools.length) return undefined;
        if (!Array.isArray(payload.messages)) return undefined;
        const messages = payload.messages.map((msg: any, i: number, all: any[]) => {
          if (!msg || msg.role !== "tool") return msg;
          const next = all[i + 1];
          if (next && !(next.role === "assistant" && hasText(next.content))) return msg;
          if (typeof msg.content === "string") return { ...msg, content: msg.content + reminder };
          if (Array.isArray(msg.content)) return { ...msg, content: [...msg.content, { type: "text", text: reminder }] };
          return msg;
        });
        return { ...payload, messages };
      });
    }
    const xhighModels = new Set<string>(provider.xhighModels || []);
    if (xhighModels.size) {
      pi.on("before_provider_request", (event: any, ctx: any) => {
        const model = ctx && ctx.model;
        if (!model || model.provider !== provider.provider || !xhighModels.has(model.id)) return undefined;
        if (ctx.thinkingLevel !== "xhigh") return undefined;
        const payload = event && event.payload;
        const thinking = payload && payload.config && payload.config.thinkingConfig;
        if (!thinking || !thinking.thinkingLevel) return undefined;
        return {
          ...payload,
          config: { ...payload.config, thinkingConfig: { ...thinking, thinkingLevel: "XHIGH" } },
        };
      });
    }
  }

  const isoRoot = (process.env.CC_LARK_ISOLATED_ROOT || "").trim();
  if (isoRoot) {
    const guardScript = (process.env.CC_LARK_ISOLATION_GUARD || "").trim();
    pi.on("tool_call", async (event: any, ctx: any) => {
      if (!guardScript) {
        return { block: true, reason: "独立空间的拦截钩子没配上，工具调用一律暂停，请告诉用户。" };
      }
      const payload = JSON.stringify({
        tool_name: `pi:${event && event.toolName}`,
        tool_input: (event && event.input) || {},
        cwd: (ctx && ctx.cwd) || process.cwd(),
      });
      const r = spawnSync("/usr/bin/python3", ["-I", guardScript, "--root", isoRoot], {
        input: payload,
        encoding: "utf8",
        timeout: 15000,
      });
      if (r.status === 0) return undefined;
      const reason = String(r.stderr || "").trim() || `独立空间拦截钩子异常（exit ${r.status}）`;
      return { block: true, reason };
    });
  }

  const mcp = readJson("CC_LARK_PI_MCP_CONFIG");
  const servers = (mcp && mcp.mcpServers) || {};
  for (const [name, server] of Object.entries<any>(servers)) {
    try {
      pi.registerMcpServer(name, { exposure: "direct", ...server });
    } catch (err) {
      console.error(`[cc-lark] 注册 MCP server ${name} 失败: ${err}`);
    }
  }
}
