import { test } from 'node:test'
import assert from 'node:assert/strict'
import { workList, byStatus, validPlan, toggleDirectory, targets, tally, restorePrompt, editionName, seedLabel } from '../src/lib/library.mjs'

const file=(key,props={})=>({key,path:'/media/'+key,ids:[],name:key,av:'ABC-101',work:'abc',size:10,roles:[],links:[],kinds:['exact'],sha256:'same',...props})
const group=(...items)=>workList({items}, {})[0]
test('one cover per work, hard links are aliases',()=>{
 const g=group(file('a'),file('b'),file('link',{physical:'/media/a'}))
 assert.equal(g.files.length,2)
 assert.ok(g.duplicate)
 assert.ok(byStatus(g,'exact'))
})
test('automatic selection requires a verified copy or a ranked decision and retains the preferred version',()=>{
 const g=group(file('a',{subtitle:'中文字幕'}),file('b'),file('c',{sha256:'other'}),file('d',{watched:true}))
 const plan={best:'a',drop:['b']}
 assert.ok(validPlan(g,plan))
 const ranked={best:'a',drop:['c'],priority:{c:'清晰度较低'},labels:{a:'1 · LTX中字',c:'10 · 普通'}}
 assert.ok(validPlan(g,ranked))
 assert.ok(!validPlan(g,{...ranked,labels:{}}))
 assert.ok(!validPlan(g,{...ranked,drop:['c','c']}))
 for(const protectedField of ['busy','seeding','favorite','shared','subscribed','playProgress','protected']){
  assert.ok(!validPlan(group(file('a'),file('c',{sha256:'other',[protectedField]:true})),ranked))
 }
 for(const key of ['a','c','d','missing'])assert.ok(!validPlan(g,{...plan,drop:[key]}))
 for(const props of [{remembered:true},{conflict:true},{kinds:['parts','exact']},{kinds:['transcode','exact']}])
   assert.ok(!validPlan({...g,...props},plan))
 assert.ok(validPlan({...g,conflict:true},{best:'',drop:[],review:true}))
})
test('a verified playback and seed pair can spare a third version only',()=>{
 const source=file('a',{seeding:true,kinds:['transcode'],protected:'做种路径'})
 const playback=file('b',{playback_role:'playback',protected:'保留关联播放版'})
 const third=file('c')
 const plan={best:'b',drop:['c']}
 assert.ok(validPlan(group(source, playback, third),plan))
 assert.ok(!validPlan(group(source, file('b'), third),plan))
 assert.ok(!validPlan(group(source, playback, third),{...plan,drop:['a']}))
 const old=file('c',{binding:'历史转码记录',reason:'原片或 qB 路径已变化'})
 assert.ok(group(file('a'),old).conflict)
 assert.ok(!group(file('a'),{...old,playback_role:'archived'}).conflict)
 assert.ok(group(file('a'),{...old,playback_role:'archived',blocked:true}).conflict)
})
test('directory chips remove overlaps without losing sibling names',()=>{
 assert.deepEqual(toggleDirectory(['/media/a','/media/ab'],'/media/a/x'),['/media/ab','/media/a/x'])
 assert.deepEqual(toggleDirectory(['/media/a/x','/media/a/y'],'/media/a'),['/media/a'])
 assert.deepEqual(toggleDirectory(['C:\\media\\a'],'C:\\media\\a\\b'),['C:\\media\\a\\b'])
 assert.deepEqual(toggleDirectory(['/media/a'],'/media/a'),[])
})
test('selection by itself is not an instruction to recycle',()=>{
 const g=group(file('a'),file('b'))
 assert.deepEqual(targets([g],'duplicates',{}),[])
 assert.deepEqual(targets([g],'duplicates',{abc:['a']}).map(f=>f.key),['a'])
 assert.equal(targets([g],'all',{}).length,2)
 assert.equal(targets([g],'source',{}).length,0)
})
test('Jellyfin missing is a state with no playable input',()=>{
 const g=group(file('a',{pending:true}))
 assert.ok(byStatus(g,'pending')&&g.attention)
 assert.equal(targets([g],'subtitle',{}).length,0)
 assert.equal(targets([g],'playback',{}).length,0)
})
test('impact includes each file, seeds, copies and sidecars',()=>{
 const items=[{files:[{role:'播放版',size:17},{role:'做种原片',size:55},{role:'配套文件',size:2}],hash:'one',unsubscribe:true}]
 assert.deepEqual(tally(items),{play:1,raw:1,copies:0,side:1,seeds:1,subscriptions:1,blocks:0,bytes:74})
})

test('standard history remains searchable and is not another duplicate or a warning',()=>{
  const previous_versions=[{path:'/retained',hash:'ab12c4',subtitle_present:false,seed_state:'missing'}]
  const g=group(file('play',{ids:['one'],previous_versions}))
  assert.equal(g.status,'已入库')
  assert.ok(!g.duplicate && !g.attention && byStatus(g,'history'))
  assert.ok(g.text.includes('ab12c4') && g.text.includes('/retained'))
  assert.equal(group(file('old',{ids:['one'],upgrade_state:'processing'})).status,'旧版可播 · 正在洗版')
  assert.equal(group(file('old',{ids:['one'],upgrade_state:'switching'})).status,'正在确认新版')
  const conflict=group(file('conflict',{ids:['one'],previous_versions,blocked:true}))
  assert.equal(conflict.status,'关联待核对')
  assert.ok(conflict.attention)
  assert.equal(editionName({height:2160,codec:'av1'}),'4K · AV1')
  assert.equal(seedLabel('stoppedUP'),'已停止')
  assert.equal(seedLabel('unknown'),'暂无法读取')
  assert.equal(seedLabel('missing'),'未找到种子')
})

test('a verified recycled source is explained and still excluded from automatic cleanup',()=>{
  const play=file('a',{ids:['one'],standard:true,source_recycled:true,blocked:true,binding:'历史转码记录'})
  const g=group(play)
  assert.equal(g.status,'原片已回收')
  assert.ok(!g.attention && !g.conflict)
  assert.deepEqual(targets([g],'source',{}),[])
  assert.deepEqual(targets([g],'subtitle',{}),[play])
  assert.ok(!validPlan(group(play,file('b')),{best:'a',drop:['b']}))
  assert.ok(group(play,file('b',{blocked:true})).conflict)
  assert.ok(group({...play,metadata:{conflict:'编号不符'}}).conflict)
})

test('one recovery confirmation describes just the effects of the journal',()=>{
  assert.equal(restorePrompt({}),'按原路径恢复文件？')
  const prompt=restorePrompt({unsubscribe:true,block:true,hash:'ab12',subtitles:[{}]})
  assert.match(prompt,/文件和订阅？\n恢复种子并校验已有数据，保持停止/)
  assert.match(prompt,/撤销本次设置的下载限制/)
  assert.match(prompt,/编辑过的字幕会保留/)
})
