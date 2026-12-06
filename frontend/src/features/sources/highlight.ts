import { createHighlighterCore } from 'shiki/core'
import { createJavaScriptRegexEngine } from 'shiki/engine/javascript'
import githubLight from 'shiki/themes/github-light.mjs'

const grammars = {
  python: () => import('shiki/langs/python.mjs'),
  javascript: () => import('shiki/langs/javascript.mjs'),
  typescript: () => import('shiki/langs/typescript.mjs'),
  jsx: () => import('shiki/langs/jsx.mjs'),
  tsx: () => import('shiki/langs/tsx.mjs'),
  json: () => import('shiki/langs/json.mjs'),
  bash: () => import('shiki/langs/bash.mjs'),
  yaml: () => import('shiki/langs/yaml.mjs'),
}
const highlighter = createHighlighterCore({
  themes: [githubLight],
  langs: [],
  engine: createJavaScriptRegexEngine(),
})

export async function highlight(lines: string[], language: string) {
  if (!Object.hasOwn(grammars, language)) return undefined
  const lang = language as keyof typeof grammars
  const instance = await highlighter
  if (!instance.getLoadedLanguages().includes(lang)) await instance.loadLanguage(grammars[lang]())
  const { tokens } = instance.codeToTokens(lines.join('\n'), { lang, theme: 'github-light' })
  // Keep the API's LF-based line boundaries and text even if a grammar normalizes input.
  if (tokens.length !== lines.length ||
      tokens.some((row, i) => row.map(token => token.content).join('') !== lines[i])) return undefined
  return tokens
}
