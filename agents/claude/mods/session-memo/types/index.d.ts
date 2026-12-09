declare module 'claude-code' {
  interface PluginState {
    'session-memo': {
      doc: Shaped<string>
      buffer: Shaped<string>
      mode: Shaped<'edit' | 'view'>
    }
  }
}
