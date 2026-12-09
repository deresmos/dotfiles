import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

const PANE = 'session-memo'
const doc = atom({ plugin: 'session-memo', key: 'doc' } as const, '', {
  shape: 'doc-1',
})
const buffer = atom({ plugin: 'session-memo', key: 'buffer' } as const, '', {
  shape: 'buffer-1',
})

const mode = atom({ plugin: 'session-memo', key: 'mode' } as const, 'edit', {
  shape: 'mode-1',
})

const BORDER = '#30363d'
const MUTED = '#8b949e'
const SAVE_DELAY_MS = 1200

const TODO = /^(\s*)[-*]\s+\[([ xX])\]\s?(.*)$/

const toggleLine = (text: string, index: number) =>
  text
    .split('\n')
    .map((line, i) =>
      i === index ? line.replace(/\[([ xX])\]/, (_, c) => (c === ' ' ? '[x]' : '[ ]')) : line,
    )
    .join('\n')

const HELP = [
  '/memo          メモのパネルを開く(フォーカスで編集、外すと表示。マークダウン可)',
  '/memo <text>   メモの末尾に1行追加',
  '/memo show     メモ全文をチャットに表示',
  '/memo clear    メモを全削除',
].join('\n')

let pending: { cancel: () => void } | undefined
let lastSwitch = 0

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'memo',
      description: 'セッションメモのパネルを開く / 1行追加する',
    })
    const latest = await read($, buffer)
    await update($, doc, () => latest, { lasts: 'transcript' })
    return next(e)
  })

  on('command.run', { command: 'memo' }, async ($, e) => {
    const args = e.args.trim()

    if (args === '') {
      await $.ui.open({ id: PANE, title: 'Session memo', focus: true })
      return { text: 'メモパネルを開きました。' }
    }
    if (args === 'help') return { text: HELP }
    if (args === 'show') {
      const text = await read($, buffer)
      return { text: text === '' ? 'メモはまだありません。' : text }
    }
    if (args === 'clear') {
      pending?.cancel()
      await update($, doc, () => '', { lasts: 'transcript' })
      await update($, buffer, () => '', { lasts: 'transcript' })
      return { text: 'メモを削除しました。' }
    }

    pending?.cancel()
    const current = await read($, buffer)
    const next = current === '' ? args : current.replace(/\n*$/, '\n') + args
    await update($, doc, () => next, { lasts: 'transcript' })
    await update($, buffer, () => next, { lasts: 'transcript' })
    return { text: 'メモに追加しました。' }
  })

  on('ui.focus', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    const isCheckbox = (e.element ?? '').startsWith('check-')
    if (!isCheckbox && Date.now() - lastSwitch > 400 && (await read($, mode)) === 'view') {
      await update($, mode, () => 'edit', { lasts: 'transcript' })
    }
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button, Input, Markdown } = $.ui.resolve(e)
    const isEditing = e.props.isFocused && (await read($, mode)) === 'edit'
    const rows = Math.max(8, (e.viewport?.rows ?? 24) - 6)

    const toggle = async (index: number) => {
      const next = toggleLine(await read($, buffer), index)
      await update($, doc, () => next, { lasts: 'transcript' })
      await update($, buffer, () => next, { lasts: 'transcript' })
    }

    const renderView = (text: string) => {
      const parts: any[] = []
      let buf: string[] = []
      const flush = (at: number) => {
        const md = buf.join('\n')
        if (md.trim() !== '') parts.push(<Markdown key={`md-${at}`} text={md} />)
        buf = []
      }
      text.split('\n').forEach((line, i) => {
        const t = TODO.exec(line)
        if (!t) {
          buf.push(line)
          return
        }
        flush(i)
        const done = t[2] !== ' '
        parts.push(
          <Box key={`todo-${i}`} gap={1} marginLeft={Math.min((t[1] ?? '').length, 8)}>
            <Button
              key={`check-${i}`}
              label={done ? '☑' : '☐'}
              plain
              onPress={() => toggle(i)}
            />
            <Text strikethrough={done} dimColor={done}>
              {t[3]}
            </Text>
          </Box>,
        )
      })
      flush(text.length)
      return parts
    }

    if (isEditing) {
      const text = await read($, doc)
      return (
        <Box flexDirection="column" padding={1}>
          <Box flexDirection="column" borderStyle="round" borderColor={BORDER} paddingX={2} paddingY={1}>
            <Input
              key="body"
              rows={rows}
              value={text}
              placeholder="メモを書く(マークダウン可)"
              autoFocus
              onInput={v => {
                pending?.cancel()
                void update($, buffer, () => v, { lasts: 'transcript' })
                pending = $.clock.after(SAVE_DELAY_MS, () => {
                  void update($, doc, () => v, { lasts: 'transcript' })
                })
              }}
              onSubmit={v => {
                pending?.cancel()
                lastSwitch = Date.now()
                void update($, buffer, () => v, { lasts: 'transcript' })
                void update($, doc, () => v, { lasts: 'transcript' })
                void update($, mode, () => 'view', { lasts: 'transcript' })
              }}
            />
          </Box>
        </Box>
      )
    }

    const text = await read($, buffer)
    return (
      <Box flexDirection="column" padding={1}>
        <Box flexDirection="column" borderStyle="round" borderColor={BORDER} paddingX={2} paddingY={1}>
          <Box justifyContent="flex-end">
            <Button
              key="edit"
              label="編集"
              plain
              onPress={() => update($, mode, () => 'edit', { lasts: 'transcript' })}
            />
          </Box>
          {text.trim() === '' ? (
            <Text color={MUTED}>メモなし。パネルをクリックして書き始める</Text>
          ) : (
            renderView(text)
          )}
        </Box>
      </Box>
    )
  })
}
