// node --test src/polyfills.test.mjs（CI「前端自检与构建」里跑）
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { patchMediaQueryList } from './polyfills.js'

// 仿 iOS 13：只有 addListener/removeListener
function OldMQL() { this.fns = [] }
OldMQL.prototype.addListener = function (fn) { this.fns.push(fn) }
OldMQL.prototype.removeListener = function (fn) { this.fns = this.fns.filter(f => f !== fn) }
OldMQL.prototype.fire = function (e) { this.fns.forEach(f => f(e)) }

test('缺 addEventListener 时补上，change 映射到老写法', () => {
  assert.equal(patchMediaQueryList(OldMQL.prototype), true)
  const q = new OldMQL()
  const got = []
  const fn = e => got.push(e.matches)
  q.addEventListener('change', fn)
  q.fire({ matches: true })
  q.removeEventListener('change', fn)
  q.fire({ matches: false })
  assert.deepEqual(got, [true])
})

test('handleEvent 对象也能加和移除', () => {
  const q = new OldMQL()
  const got = []
  const obj = { handleEvent: e => got.push(e.matches) }
  q.addEventListener('change', obj)
  q.fire({ matches: true })
  q.removeEventListener('change', obj)
  q.fire({ matches: false })
  assert.deepEqual(got, [true])
})

test('非 change 事件忽略，不抛错', () => {
  const q = new OldMQL()
  q.addEventListener('other', () => {})
  assert.equal(q.fns.length, 0)
})

test('浏览器自带 addEventListener 时不动', () => {
  const own = () => {}
  const proto = { addEventListener: own, addListener() {} }
  assert.equal(patchMediaQueryList(proto), false)
  assert.equal(proto.addEventListener, own)
})
