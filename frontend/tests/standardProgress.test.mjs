import { test } from 'node:test'
import assert from 'node:assert/strict'
import { standardDisplay, standardNote } from '../src/lib/standardProgress.mjs'

test('Worker completion does not imply library publication', () => {
  const progress = { active: 'caption', phase: 'publish', published: true, original: true,
    stages: [{ key: 'caption', name: '字幕发布', state: 'running', text: '待识别', percent: null }] }
  const display = standardDisplay({ status: 'completed', standard_progress: progress })
  assert.equal(display.canDelete, false)
  assert.equal(display.showProgress, false)
  assert.equal(display.statusLabel, '待识别')
  assert.match(standardNote(progress), /原片可播 · 字幕已发布/)
  assert.doesNotMatch(standardNote(progress), /已入库/)
  assert.deepEqual(standardDisplay({}), {})
})

test('only a live encode updates the active percentage', () => {
  const progress = { phase: 'processing', active: 'encode', stages: [
    { key: 'encode', state: 'running', name: 'AV1 转码', text: '编码中', percent: 21 }] }
  const row = { standard_progress: progress, status: 'transcoding' }
  assert.equal(standardDisplay(row, { progress: 0.64 }).progressPercent, 64)
  assert.equal(progress.stages[0].percent, 21)
  assert.equal(standardDisplay(row, { progress: 1 }).progressPercent, 99)
  assert.equal(standardDisplay(row, { progress: NaN }).progressPercent, 21)
  progress.phase = 'done'
  assert.equal(standardDisplay(row).canDelete, true)
  assert.match(standardNote(progress), /已入库/)
})

test('an available but unselected track is explicit during verification and after the switch', () => {
  const progress = { phase: 'publish', active: 'verify', original_subtitles: true,
    manual_subtitle_selection: true, stages: [{ key: 'verify', name: '视频验收', text: '等待中' }] }
  assert.match(standardNote(progress), /原片可播 · 简中可用，核对时未默认选中/)
  progress.phase = 'indexing'
  assert.doesNotMatch(standardNote(progress), /原片可播/)
  progress.phase = 'settling'
  progress.final_subtitles = true
  assert.match(standardNote(progress), /AV1 可播 · 简中可用/)
  progress.phase = 'done'
  assert.match(standardNote(progress), /已入库 · 简中可用/)
})
