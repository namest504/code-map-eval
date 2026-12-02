// Code map hooks for omp, backed by code-map.py in this directory (the Claude Code hooks run it too):
// - each prompt: where the symbols and files named in the prompt live
// - after an edit: a short ranked list of other files the edit may affect
import { spawn } from "node:child_process";
import { isAbsolute, join } from "node:path";

const SCRIPT = join(import.meta.dir, "code-map.py");
const TIMEOUT_MS = 10_000;
const EDIT_TOOLS: Record<string, true> = { edit: true, write: true, ast_edit: true };

function runCodeMap(command: string, input: object, cwd: string): Promise<string> {
	const { promise, resolve } = Promise.withResolvers<string>();
	const child = spawn("python3", [SCRIPT, command], { cwd, stdio: ["pipe", "pipe", "ignore"] });
	let out = "";
	const timer = setTimeout(() => child.kill(), TIMEOUT_MS);
	child.stdout.on("data", chunk => {
		out += chunk;
	});
	child.on("error", () => {
		clearTimeout(timer);
		resolve("");
	});
	child.on("close", code => {
		clearTimeout(timer);
		resolve(code === 0 ? out.trim() : "");
	});
	child.stdin.end(JSON.stringify(input));
	return promise;
}

function editedPaths(input: Record<string, unknown> | undefined, cwd: string): string[] {
	if (!input) return [];
	const raw = [input.path, input.file_path, ...(Array.isArray(input.paths) ? input.paths : [])];
	return raw.filter((p): p is string => typeof p === "string" && p.length > 0).map(p => (isAbsolute(p) ? p : join(cwd, p)));
}

export default function (pi) {
	pi.on("before_agent_start", async (event, ctx) => {
		if (event.reason === "revive" || !event.prompt?.trim()) return;
		const text = await runCodeMap("prompt", { prompt: event.prompt, cwd: ctx.cwd }, ctx.cwd);
		if (!text) return;
		return { message: { customType: "code-map", content: text, display: false, attribution: "agent" } };
	});

	pi.on("tool_result", async (event, ctx) => {
		if (event.isError || !EDIT_TOOLS[event.toolName]) return;
		const paths = editedPaths(event.input, ctx.cwd);
		if (paths.length === 0) return;
		const session = ctx.sessionManager?.getSessionId?.();
		const text = await runCodeMap("post-edit", { cwd: ctx.cwd, paths, session }, ctx.cwd);
		if (!text) return;
		return { additionalContext: text };
	});
}
