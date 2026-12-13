// Use the same parser and file set as type checking. Components must use the
// session client so they cannot forget request protections or expiry handling.
import ts from "typescript";
import path from "node:path";

const config = ts.readConfigFile("tsconfig.json", ts.sys.readFile);
const project = ts.parseJsonConfigFileContent(
  config.config,
  ts.sys,
  process.cwd(),
);
const client = path.resolve("ui/session.ts");
const network = new Set([
  "fetch",
  "XMLHttpRequest",
  "WebSocket",
  "EventSource",
  "sendBeacon",
]);
for (const file of project.fileNames) {
  if (/\.test\.tsx?$/.test(file)) continue;
  const source = ts.createSourceFile(
    file,
    ts.sys.readFile(file),
    ts.ScriptTarget.Latest,
  );
  function inspect(node) {
    if (ts.isIdentifier(node)) {
      const { line } = source.getLineAndCharacterOfPosition(
        node.getStart(source),
      );
      if (network.has(node.text) && file !== client) {
        console.error(
          `${file}:${line + 1} Route browser requests through ui/session.ts`,
        );
        process.exitCode = 1;
      }
      if (
        file === client &&
        ["localStorage", "sessionStorage"].includes(node.text)
      ) {
        console.error(`${file}:${line + 1} Keep the pairing token in memory`);
        process.exitCode = 1;
      }
    }
    ts.forEachChild(node, inspect);
  }
  inspect(source);
}
