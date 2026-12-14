// Follow the same module paths and source set as tsc. The personal portal
// and the fleet console share the session client and workspace switcher.
import ts from "typescript";
import path from "node:path";

const config = ts.readConfigFile("tsconfig.json", ts.sys.readFile);
if (config.error) throw Error(config.error.messageText);
const project = ts.parseJsonConfigFileContent(
  config.config,
  ts.sys,
  process.cwd(),
);
if (project.errors.length || !project.fileNames.length)
  throw Error("Cannot determine UI source files");

const network = new Set([
  "fetch",
  "XMLHttpRequest",
  "WebSocket",
  "EventSource",
  "sendBeacon",
]);
const shared = new Set(["ui/session.ts", "ui/space.tsx"]);
const storage = {
  localStorage: new Set(["ui/main.tsx", "ui/requests.tsx"]),
  sessionStorage: new Set(["ui/work/returnLink.ts"]),
  indexedDB: new Set(),
};
function zone(file) {
  if (file === "ui/portal.ts") return "router";
  if (shared.has(file)) return "shared";
  return file.startsWith("ui/work/") ? "personal" : "fleet";
}
function relative(file) {
  return path.relative(process.cwd(), file).split(path.sep).join("/");
}
for (const file of project.fileNames) {
  if (/\.test\.tsx?$/.test(file)) continue;
  const name = relative(file);
  const source = ts.createSourceFile(
    file,
    ts.sys.readFile(file),
    ts.ScriptTarget.Latest,
  );
  function report(node, message) {
    const { line } = source.getLineAndCharacterOfPosition(
      node.getStart(source),
    );
    console.error(`${name}:${line + 1} ${message}`);
    process.exitCode = 1;
  }
  function inspect(node) {
    const spec =
      ts.isImportDeclaration(node) || ts.isExportDeclaration(node)
        ? node.moduleSpecifier
        : ts.isCallExpression(node) &&
            node.expression.kind === ts.SyntaxKind.ImportKeyword
          ? node.arguments[0]
          : undefined;
    if (spec && ts.isStringLiteralLike(spec)) {
      const resolved = ts.resolveModuleName(
        spec.text,
        file,
        project.options,
        ts.sys,
      ).resolvedModule;
      if (resolved && !resolved.isExternalLibraryImport) {
        const target = relative(resolved.resolvedFileName);
        const entry =
          zone(name) === "router" &&
          ts.isCallExpression(node) &&
          ["ui/main.tsx", "ui/work/main.tsx"].includes(target);
        if (
          !entry &&
          zone(target) !== "shared" &&
          zone(target) !== zone(name)
        ) {
          report(node, `Keep ${zone(name)} UI independent of ${target}`);
        }
      }
    }
    const key = ts.isIdentifier(node)
      ? node.text
      : ts.isElementAccessExpression(node) &&
          ts.isStringLiteralLike(node.argumentExpression)
        ? node.argumentExpression.text
        : undefined;
    if (network.has(key) && name !== "ui/session.ts")
      report(node, "Route browser requests through ui/session.ts");
    if (Object.hasOwn(storage, key) && !storage[key].has(name))
      report(node, `Keep ${zone(name)} data in memory. Unexpected ${key}`);
    ts.forEachChild(node, inspect);
  }
  inspect(source);
}
