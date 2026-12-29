// stdin: LaTeX 문자열 배열(JSON) -> stdout: HTML 배열. 그리지 못한 수식은 null.
const katex = require("./katex.min.js");
let text = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (part) => (text += part));
process.stdin.on("end", () => {
  const out = JSON.parse(text).map((latex) => {
    try {
      return katex.renderToString("\\displaystyle " + latex, { output: "html", strict: "ignore", throwOnError: true,
        macros: { "\\arraystretch": "0.85" } });
    } catch (error) {
      return null;
    }
  });
  process.stdout.write(JSON.stringify(out));
});
