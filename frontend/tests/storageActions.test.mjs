import assert from 'node:assert/strict'
import test from 'node:test'
import { storageRequest, storageRows } from '../src/lib/storageActions.mjs'

const record = {
  id: 'attempt', task_id: 'task', artifact_id: 'staged', can_clean: true,
  temporary_path: 'file.part', output_path: 'final.mkv',
  temporary: { state: 'present', stamp: 'temp-stamp' },
  output: { state: 'present', stamp: 'output-stamp' }
}

test('仅已确认的临时文件允许清理，请求不传入任意路径', () => {
  const [temp, output] = storageRows({ artifacts: [record] })
  assert.equal(storageRequest(temp, 'clean', true, () => false), null)
  assert.equal(storageRequest({ ...temp, busy: true }, 'clean', true, () => true), null)
  assert.equal(storageRequest({ ...temp, can_clean: false }, 'clean', true, () => true), null)
  assert.equal(storageRequest(output, 'clean', true, () => true), null)
  assert.deepEqual(storageRequest(temp, 'clean', true, () => true), {
    action: 'clean', scope: 'worker', job_id: 'attempt', task_id: 'task', remote: true,
    artifact_id: 'staged', stamp: 'temp-stamp', confirmed: true
  })
})

test('成品校验只读，标记保留需要确认，正在使用和缺失的文件不能操作', () => {
  const [product] = storageRows({ products: [record] })
  assert.equal(storageRequest(product, 'clean', false, () => true), null)
  const verify = storageRequest(product, 'verify', true, () => assert.fail())
  assert.equal(verify.confirmed, false)
  assert.equal(verify.scope, 'controller')
  assert.equal(verify.stamp, 'output-stamp')
  assert.equal(storageRequest(product, 'keep', true, () => false), null)
  assert.equal(storageRequest(product, 'keep', true, () => true).confirmed, true)
  assert.equal(storageRequest({ ...product, file: {} }, 'verify', false), null)
  assert.deepEqual(storageRows({ artifacts: [{ ...record, temporary: { state: 'missing' }, output: { state: 'missing' } }] }), [])
})
