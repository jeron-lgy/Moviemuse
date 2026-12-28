import { test } from 'node:test'
import assert from 'node:assert/strict'
import { auditMatches, filmLink, findFilm, filmTask, matchesAudit, matchesTab, reviewLink, subscriptionTabs } from '../src/lib/filmNavigation.mjs'
import { byStatus, versionDifference, workList, validPlan } from '../src/lib/library.mjs'

const item = { id: 'AA-123', jellyfin_item_id: 'play', jellyfin_path: '/video.mp4', library_status: 'in_library' }
const file = { work: 'g1', ids: ['play'], path: '/video.mp4', av: 'AA-123', links: [], size: 10, key: 'v' }
const group = { key: 'g1', files: [file] }

test('an upgrade remains visible as both in progress and in the library', () => {
  assert.deepEqual(subscriptionTabs.map(([key]) => key), ['all', 'waiting', 'active', 'library'])
  const upgrade = { ...item, standard_phase: 'downloading', presentation: { key: 'washing' } }
  assert.equal(matchesTab(upgrade, 'library'), true)
  assert.equal(matchesTab(upgrade, 'active'), true)
  assert.equal(matchesTab(upgrade, 'waiting'), false)
  assert.equal(matchesTab({ presentation: { key: 'original' } }, 'active'), true)
  assert.equal(matchesTab({ presentation: { key: 'review' }, standard_phase: 'held' }, 'active'), true)
  assert.equal(matchesTab({ presentation: { key: 'waiting' } }, 'active'), false)
})

test('a missing historical file cannot keep an old in-library badge, a paused upgrade keeps its old version', () => {
  const review = { ...item, display_status: 'in_library', presentation: { key: 'review', audit_code: 'missing' } }
  assert.equal(matchesTab(review, 'library'), false)
  assert.equal(matchesTab(review, 'all'), true)
  assert.equal(matchesTab(item, 'library'), true)
  const paused = { ...item, presentation: { key: 'review' }, standard_phase: 'held', standard_progress: { upgrade: true } }
  assert.equal(matchesTab(paused, 'library'), true)
  assert.equal(matchesTab(paused, 'active'), true)
})

test('film links never carry batch selection and stale playback identifiers cannot pick a different copy', () => {
  assert.deepEqual(filmLink(item).query, { film: item.id, play: 'play' })
  assert.equal(filmLink({ ...item, standard_item_id: 'new' }).query.play, 'new')
  assert.equal(reviewLink(item.id, 'E').query.review, 'E')
  assert.equal(reviewLink(item.id, 'unknown').query.review, '1')
  assert.equal(findFilm([group], item.id, 'play'), group)
  assert.equal(findFilm([group], item.id, 'stale'), null)
  assert.equal(findFilm([group], 'BB-123', 'play'), null)
  assert.equal(findFilm([group, group], item.id, 'play'), null)
  assert.equal(findFilm([group, group], item.id), null)
  assert.equal(findFilm([group], item.id, 'alias', [{ ...file, ids: ['alias'] }]), group)
})

test('film details link to one live task for that exact version, even through a hard link', () => {
  const held = { ...item, standard_item_id: 'play', standard_phase: 'held', standard_task_id: 'job1' }
  assert.equal(filmTask(group, [file], [held]), held)
  assert.equal(filmTask(group, [file], [item]), null)
  assert.equal(filmTask(group, [file], [{ ...held, standard_item_id: 'gone' }]), null)
  assert.equal(filmTask(group, [file], [{ ...held, id: 'BB-123' }]), null)
  assert.equal(filmTask(group, [file, { ...file, work: 'g2' }], [held]), null)
  assert.equal(filmTask(group, [file], [held, { ...held, standard_task_id: 'job2' }]), null)
  assert.equal(filmTask(group, [{ ...file, ids: [] }, { ...file, path: '/alias.mp4' }], [held]), held)
})

test('a bound in-flight number opens its exact item without broadening number-only lookup', () => {
  const number = 'MMPLAY-32801001'
  const row = { ...file, av: '', number: '', playback_av: number }
  const current = workList({ items: [row] }, {})[0]
  const sub = { id: number, standard_phase: 'processing', standard_item_id: 'play' }
  assert.equal(current.code, number)
  assert.equal(findFilm([current], number, 'play'), current)
  assert.equal(filmTask(current, [row], [sub]), sub)
  assert.equal(findFilm([current], number, 'gone'), null)
  assert.equal(findFilm([current], number), null)
  assert.equal(findFilm([current], 'OTHER-32801001', 'play'), null)
})

test('only saved verified records enter the transcode and subtitle filters, missing records stay reviewable', () => {
  const ok = { ...item, presentation: { audit_code: 'ok', needs_transcode: true, needs_subtitle: true } }
  const missing = { ...item, jellyfin_item_id: 'gone', presentation: { audit_code: 'missing', needs_transcode: true } }
  const version = { ...item, presentation: { audit_code: 'version' } }
  assert.ok(matchesAudit(ok, 'verified'))
  assert.ok(matchesAudit(version, 'version'))
  assert.ok(matchesAudit(ok, 'subtitle'))
  assert.ok(!matchesAudit(missing, 'transcode'))
  assert.deepEqual(auditMatches([group], [ok, missing], 'transcode'), { linked: new Set(['g1']), missing: [] })
  assert.deepEqual(auditMatches([group], [ok, missing], 'missing'), { linked: new Set(), missing: [missing] })
  assert.equal(auditMatches([group], [{ ...ok, jellyfin_path: '/wrong.mp4' }], 'verified').linked.size, 0)
})

test('missing artwork and conflicting numbers have different cleanup consequences', () => {
  const works = metadata => workList({ items: [{ ...file, metadata }] }, {})[0]
  assert.equal(works({ missing: ['海报'] }).attention, false)
  assert.equal(works({ conflict: 'NFO 番号冲突' }).attention, true)
  assert.ok(byStatus(works({ conflict: 'NFO 番号冲突' }), 'conflict'))
  assert.ok(byStatus({ kinds: ['transcode'] }, 'transcode'))
})

test('visible quality differences do not veto a reviewed, ranked choice', () => {
  const keep = { ...file, codec: 'av1', height: 1080 }
  const drop = { ...file, key: 'd', path: '/older.mp4', codec: 'hevc', height: 2160, subtitle: '中文字幕' }
  const notes = versionDifference(drop, [keep, { ...drop, seeding: true }])
  for (const text of ['分辨率降低', '未识别到中文字幕', '编码不同']) assert.ok(notes.includes(text))
  assert.equal(versionDifference(drop, [{ ...drop, codec: 'H265' }]), '')
  const work = workList({ items: [keep, drop] }, {})[0]
  assert.ok(validPlan(work, { best: 'v', drop: ['d'], priority: { d: '版本优先级' }, labels: { v: '优先', d: '次选' } }))
})

test('film navigation follows the active edition even if the cached subscription still shows an older job', () => {
  const current = {...file,current_version:{task:'active'},previous_versions:[{task:'older'}]}
  const stale = {...item,standard_phase:'done',standard_item_id:'play',standard_task_id:'older'}
  assert.equal(filmTask(group,[current],[stale]).standard_task_id,'active')
  assert.ok(filmTask(group,[current],[]).editionOnly)
  assert.equal(filmTask(group,[{...current,upgrade_task:'future',upgrade_state:'processing'}],[stale]).standard_task_id,'future')
  assert.equal(filmTask(group,[{...current,blocked:true}],[stale]),null)
  assert.equal(filmTask(group,[{...current,blocked:true,source_recycled:true}],[stale]).standard_task_id,'active')
  assert.equal(filmTask(group,[current,{...file,work:'g2'}],[stale]),null)
})
