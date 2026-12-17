import assert from 'node:assert/strict'
import test from 'node:test'
import { defineComponent, h } from 'vue'
import { fakeWindow } from './load-source.mjs'
import { allNodes, flush, mountSource, text } from './vue-harness.mjs'

const primitives = (...names) => Object.fromEntries(names.map(name => [name, defineComponent({
  inheritAttrs: false,
  setup: (_props, { attrs, slots }) => () => h(name, attrs, slots.default?.()),
})]))

const base = '/api/settings/chatgpt'

async function mount(t, fields = {}, locale = 'zh-CN') {
  const calls = []
  const state = {
    provider: 'api', authorized: true, model: '', daily_limit: 100, used_today: 5,
    blocked_until: null, expires_at: null, needs_rebind: false, ...fields,
  }
  fakeWindow(t)
  window.confirm = () => false
  const http = async (url, opts = {}) => {
    const payload = opts.body ? JSON.parse(opts.body) : undefined
    calls.push([url, opts.method || 'GET', payload])
    if (url === base) {
      if (opts.method === 'PUT') Object.assign(state, payload, { needs_rebind: false })
      return { ...state }
    }
    if (url === base + '/models') return { models: [{ slug: 'a', display_name: 'Model A' }] }
    if (url === base + '/test') {
      state.used_today++
      if (payload.model === 'b') throw new Error('拒绝连接')
      return { ok: true }
    }
    if (url === base + '/disconnect') {
      assert.equal(opts.headers['X-Goofish-Action'], 'disconnect')
      state.authorized = false
      return { revoked: false }
    }
    throw new Error('Unexpected URL')
  }
  const { root, notices } = mountSource(t, 'src/components/settings/ChatGPTSettingsPanel.vue', {}, {
    '@/lib/http': { http },
    '@/components/ui/card': primitives('Card', 'CardContent', 'CardDescription', 'CardFooter', 'CardHeader', 'CardTitle'),
    '@/components/ui/input': primitives('Input'),
    '@/components/ui/label': primitives('Label'),
    '@/components/ui/select': primitives('Select', 'SelectTrigger', 'SelectValue', 'SelectContent', 'SelectItem'),
  }, locale)
  const fieldsOf = type => allNodes(root).filter(n => n.type === type)
  const button = label => fieldsOf('Button').find(n => text(n).trim() === label)?.props
  const change = async (type, index, value) => {
    fieldsOf(type)[index].props['onUpdate:modelValue'](value)
    await flush()
  }
  await flush()
  return { root, notices, calls, button, change }
}

for (const locale of ['zh-CN', 'en-US']) {
  test(locale + ' shows local sign-in instructions and does not request a model automatically', async t => {
    const { root, calls, change } = await mount(t, { authorized: false }, locale)
    await change('Select', 0, 'chatgpt')
    assert.deepEqual(calls, [[base, 'GET', undefined]])
    assert.match(text(root), /python -m scripts.chatgpt_login/)
    assert.match(text(root), /python3 -m scripts.chatgpt_login --nas/)
    assert.doesNotMatch(text(root), /chatgptPlan\./)
    assert.equal(allNodes(root).find(n => n.type === 'a').props.href, 'https://chatgpt.com/settings/usage')
    assert.equal(allNodes(root).filter(n => n.type === 'Input').length, 0)
  })
}

test('model activation requires a confirmed, successful test for that selection', async t => {
  const { root, calls, button, change } = await mount(t)
  await change('Select', 0, 'chatgpt')
  await button('获取模型').onClick()
  await change('Select', 1, 'a')
  assert.equal(button('保存分析设置').disabled, true)
  await button('测试模型').onClick()
  assert.equal(calls.length, 2)
  window.confirm = () => true
  await button('测试模型').onClick()
  await flush()
  assert.match(text(root), /6 \/ 100/)
  assert.equal(button('保存分析设置').disabled, false)
  await change('Select', 1, 'b')
  assert.equal(button('保存分析设置').disabled, true)
  await button('测试模型').onClick()
  await flush()
  assert.match(text(root), /拒绝连接/)
  assert.match(text(root), /7 \/ 100/)
  assert.equal(button('保存分析设置').disabled, true)
  await change('Select', 1, 'a')
  await button('测试模型').onClick()
  await flush()
  await button('保存分析设置').onClick()
  assert.deepEqual(calls.at(-1), [base, 'PUT', { provider: 'chatgpt', model: 'a', daily_limit: 100 }])
})

test('the active model allows changing a valid daily limit without inference', async t => {
  const { calls, button, change } = await mount(t, { provider: 'chatgpt', model: 'a', daily_limit: 5 })
  assert.equal(button('测试模型').disabled, true)
  for (const value of [0, -1, 1001, 10.5, '']) {
    await change('Input', 0, value)
    assert.equal(button('保存分析设置').disabled, true)
  }
  await change('Input', 0, '25')
  await button('保存分析设置').onClick()
  assert.deepEqual(calls.slice(1), [[base, 'PUT', { provider: 'chatgpt', model: 'a', daily_limit: 25 }]])
})

test('disconnect needs persisted API mode plus confirmation and surfaces unverified revocation', async t => {
  const { calls, button, change, notices } = await mount(t, { provider: 'chatgpt', model: 'a' })
  await change('Select', 0, 'api')
  assert.equal(button('断开授权'), undefined)
  await button('保存分析设置').onClick()
  await flush()
  await button('断开授权').onClick()
  assert.equal(calls.length, 2)
  window.confirm = () => true
  await button('断开授权').onClick()
  await flush()
  assert.deepEqual(calls.at(-2), [base + '/disconnect', 'POST', undefined])
  assert.match(notices.at(-1).title, /远端撤销未确认/)
  assert.equal(button('断开授权'), undefined)
})

test('a depleted plan can raise the cap in API mode before testing its first model', async t => {
  const { calls, button, change } = await mount(t, { daily_limit: 5 })
  await change('Input', 0, '6')
  assert.equal(button('保存分析设置').disabled, false)
  await button('保存分析设置').onClick()
  assert.deepEqual(calls.slice(1), [[base, 'PUT', { provider: 'api', model: '', daily_limit: 6 }]])
})

test('a new authorization requires a fresh test and can rebind unchanged settings', async t => {
  const { calls, root, button, change } = await mount(t, {
    provider: 'chatgpt', model: 'a', needs_rebind: true,
  })
  assert.match(text(root), /重新测试模型/)
  assert.equal(button('保存分析设置').disabled, true)
  await change('Input', 0, '101')
  assert.equal(button('保存分析设置').disabled, true)
  await change('Input', 0, '100')
  window.confirm = () => true
  await button('测试模型').onClick()
  await flush()
  assert.match(text(root), /让新授权生效/)
  assert.equal(button('保存分析设置').disabled, false)
  await button('保存分析设置').onClick()
  await flush()
  assert.deepEqual(calls.at(-1), [base, 'PUT', { provider: 'chatgpt', model: 'a', daily_limit: 100 }])
  assert.doesNotMatch(text(root), /让新授权生效|重新测试模型/)
  assert.equal(button('保存分析设置').disabled, true)
})
