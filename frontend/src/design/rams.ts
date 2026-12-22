import rams from '../../../docs/design/rams-editorial/tokens.json'

export { rams }
type Mode = keyof typeof rams

// The pre-React stylesheet and the fleet theme engine share the same source.
export function ramsVars(mode: Mode): Record<string, string> {
  return Object.fromEntries(Object.entries(rams[mode]).map(([key, value]) => ['--' + key, String(value)]))
}

export function ramsStyleSheet(): string {
  const declarations = (mode: Mode) => Object.entries(ramsVars(mode))
    .map(([name, value]) => name + ':' + value + ';').join('')
  const light = declarations('light')
  return ':root{' + declarations('dark') + '}' +
    ':root[data-theme="light"]{' + light + '}' +
    '@media(prefers-color-scheme:light){:root:not([data-theme]){' + light + '}}'
}
