// MoviePilot 3.4.1 supplies Vue via Module Federation and registers Vuetify globally.
// Both host entry points expose this single panel, with no bundled Vue or external scripts.
let panel

export async function init(scope) {
  if (panel) return
  const share = Object.values(scope.vue || {}).find((item) => item.loaded) || Object.values(scope.vue || {})[0]
  if (!share) throw new Error('缺少 MoviePilot 共享的 Vue 运行时')
  const factory = share.lib || (await share.get())
  const vue = typeof factory === 'function' ? await factory() : factory
  panel = createPanel(vue.h ? vue : vue.default)
}

export async function get(name) {
  if (!panel || !['./Page', './Config'].includes(name)) throw new Error('无法加载边下边播面板')
  return () => ({ default: panel })
}

const modes = [
  { title: '自动使用 MP 配置', value: 'auto' },
  { title: '只使用选中的目录', value: 'select' },
  { title: '手动填写', value: 'manual' },
]
const copy = (value) => JSON.parse(JSON.stringify(value))

function createPanel({ h, ref, resolveComponent, onMounted, onBeforeUnmount }) {
  return {
    name: 'TrialStreamPanel',
    inheritAttrs: false,
    props: {
      api: { type: [Object, Function], required: true },
      pluginId: { type: String, default: 'TrialStream' },
    },
    emits: ['close', 'saved', 'layout'],
    setup(props, { emit }) {
      const ui = (name, attrs = {}, children) =>
        h(resolveComponent(name), attrs, children == null ? undefined : { default: () => children })
      const endpoint = 'plugin/' + encodeURIComponent(props.pluginId)
      const draft = ref(null)
      const report = ref(null)
      const checking = ref(false)
      const saving = ref(false)
      const error = ref('')
      const saved = ref(false)
      let baseline = ''
      let revision = 0
      let timer
      let disposed = false

      // All reads are previews. A slow result from a previous selection cannot replace a newer draft.
      async function inspect(refresh = false, delay = 0) {
        const mine = ++revision
        clearTimeout(timer)
        checking.value = true
        error.value = ''
        if (delay) {
          timer = setTimeout(() => inspect(refresh), delay)
          return
        }
        try {
          const request = { config: copy(draft.value), refresh }
          const reply = await props.api.post(endpoint + '/check', request, { feedback: 'silent' })
          if (disposed || mine !== revision) return
          if (reply?.success === false) throw new Error()
          const data = reply?.success === true ? reply.data : reply
          if (!data?.model || !Array.isArray(data.fixes) || !Array.isArray(data.downloaders)) throw new Error()
          if (!draft.value) {
            draft.value = copy(data.model)
            baseline = JSON.stringify(draft.value)
          }
          report.value = data
        } catch {
          if (!disposed && mine === revision) error.value = '无法读取下载器检查结果，请重新检查。'
        } finally {
          if (!disposed && mine === revision) checking.value = false
        }
      }

      function edit(key, value) {
        if (saving.value || disposed) return
        draft.value[key] = value
        saved.value = false
        if (key !== 'enabled') inspect(key === 'downloader', key === 'mounts' ? 350 : 0)
      }

      async function save() {
        if (disposed || saving.value || checking.value || !report.value || error.value) return
        saving.value = true
        saved.value = false
        const config = copy(draft.value)
        if (report.value.fixes.length) config.enabled = false
        try {
          // MP's injected client returns the response envelope for host configuration writes.
          const reply = await props.api.put(endpoint, config, { feedback: 'silent' })
          if (disposed) return
          if (reply?.success !== true) throw new Error()
          draft.value = config
          baseline = JSON.stringify(config)
          saved.value = true
          emit('saved', config)
          await inspect(true)
        } catch {
          if (!disposed) error.value = '插件配置保存失败。已保留你的修改，请重新检查后重试。'
        } finally {
          if (!disposed) saving.value = false
        }
      }

      onMounted(() => {
        emit('layout', { maxWidth: '64rem' })
        inspect(true)
      })
      onBeforeUnmount(() => {
        disposed = true
        clearTimeout(timer)
        revision++
      })

      const heading = (text) => h('div', { class: 'text-subtitle-1 font-weight-bold mb-3' }, text)
      const caption = (text) => h('div', { class: 'text-body-2 text-medium-emphasis text-break' }, text)
      const alert = (type, text, title) =>
        ui(
          'VAlert',
          {
            type,
            title,
            variant: 'tonal',
            density: 'compact',
            class: 'mb-3 text-break',
            icon: false,
          },
          h('div', { class: 'text-body-2 text-high-emphasis', style: { whiteSpace: 'pre-line' } }, text),
        )
      const chip = (text, color) => ui('VChip', { size: 'small', variant: 'tonal', color }, text)
      const row = (item) =>
        h('div', { class: 'mb-3' }, [
          h('div', { class: 'd-flex align-center justify-space-between flex-wrap gap-2 mb-1' }, [
            h('span', { class: 'font-weight-medium' }, item.label),
            chip(item.status, item.color),
          ]),
          item.detail && caption(item.detail),
        ])
      const input = (key, label, attrs, component = 'VSelect') =>
        ui(component, {
          label,
          modelValue: draft.value[key],
          'onUpdate:modelValue': (value) => edit(key, value),
          disabled: saving.value,
          variant: 'outlined',
          density: 'comfortable',
          hideDetails: 'auto',
          class: 'mb-3',
          ...attrs,
        })

      function editor(data, current, blocked) {
        const config = draft.value
        const enabled = !blocked && config.enabled
        const options = [
          heading('插件配置'),
          input('downloader', 'qBittorrent 下载器', {
            items: data.downloaders,
            placeholder: '选择试看任务使用的下载器',
            noDataText: '没有已启用的 qBittorrent 下载器',
          }),
          input(
            'enabled',
            '启用边下边播',
            {
              modelValue: enabled,
              disabled: blocked || checking.value || saving.value,
              color: 'primary',
              inset: true,
              hideDetails: true,
            },
            'VSwitch',
          ),
          input('mapping_mode', '目录映射', { items: modes }),
        ]
        if (config.mapping_mode === 'manual') {
          options.push(
            input(
              'mounts',
              '自定义映射（qB → MP）',
              {
                placeholder: '/downloads => /mnt/downloads',
                rows: 3,
                autoGrow: true,
                hint: '每行一组，手动规则会替代 MP 映射。',
                persistentHint: true,
              },
              'VTextarea',
            ),
          )
        } else if (current && data.selection_key) {
          if (config.mapping_mode === 'select') {
            options.push(
              input(data.selection_key, '允许读取的目录（qB → MP）', {
                key: data.selection_key,
                items: data.paths,
                multiple: true,
                chips: true,
                closableChips: true,
                modelValue: config[data.selection_key] || [],
                hideSelected: true,
                hint: '请覆盖未完成目录和完成目录，移除已失效的条目。',
                persistentHint: true,
              }),
            )
          } else if (data.paths.length) {
            options.push(
              caption(data.same_path ? '使用 MP 本地下载目录，两边路径相同' : '下载器路径映射（qB → MP）'),
              caption('只替换开头，后面的分类和子目录不变。已使用 MP 路径的任务会匹配下方同路径规则。'),
            )
            options.push(
              ...data.paths.map((path) =>
                h(
                  'div',
                  {
                    key: path.value,
                    class: 'text-body-2 py-1',
                    style: { overflowWrap: 'anywhere' },
                  },
                  path.title,
                ),
              ),
            )
          }
          if (!data.paths.length) options.push(caption('没有可用的本地目录，请检查 MP 目录或手动填写映射。'))
        }
        if (current && !checking.value && !error.value && data.coverage.length) {
          options.push(
            ui('VDivider', { class: 'my-4' }),
            ...data.coverage.map(row),
            caption('仅检查 qB 默认目录是否被映射覆盖。MP 还需要实际读取权限。'),
          )
        }
        return h('section', options)
      }

      return () => {
        const data = report.value
        const current = data && draft.value.downloader === data.model.downloader
        const blocked = !current || data.fixes.length > 0 || !!error.value
        const dirty = draft.value && JSON.stringify(draft.value) !== baseline
        const canDisable = current && data.fixes.length > 0 && draft.value.enabled
        const body = []
        if (error.value) body.push(alert('error', error.value))
        if (saved.value && !error.value) body.push(alert('success', '插件配置已保存。'))
        if (data) {
          const explainSave = current && data.needs_mp_change && !checking.value
          if (current && data.fixes.length && !checking.value) {
            const instructions = explainSave ? [...data.fixes, data.save_hint] : data.fixes
            body.push(alert('error', instructions.join('\n'), '插件当前不可用'))
          }
          const checks = [heading('下载器检查')]
          if (current && data.checks.length) {
            checks.push(...data.checks.map(row))
            if (data.task_hint) checks.push(alert('warning', data.task_hint))
            checks.push(
              caption(
                data.sample_count
                  ? '近期任务仅统计过去 60 秒内读取的未完成试看任务。'
                  : '过去 60 秒暂无未完成的试看任务记录，以上为 MP 的新任务设置。',
              ),
            )
          }
          if (!explainSave) checks.push(h('div', { class: 'mt-3' }, [alert('info', data.save_hint)]))
          body.push(
            h(
              'div',
              {
                style: {
                  display: 'grid',
                  gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 21rem), 1fr))',
                  gap: '24px',
                },
              },
              [editor(data, current, blocked), h('section', checks)],
            ),
          )
        } else if (checking.value) body.push(caption('正在读取插件配置…'))
        const status = checking.value
          ? '检查中'
          : blocked
            ? '不可用'
            : dirty
              ? '待保存'
              : data.active
                ? '已启用'
                : '未启用'
        return ui('VCard', { flat: true, class: 'd-flex flex-column', style: { maxHeight: '88dvh' } }, [
          ui('VCardTitle', { class: 'd-flex align-center flex-wrap', style: { gap: '12px' } }, [
            '边下边播',
            chip(
              status,
              checking.value ? 'secondary' : blocked ? 'error' : data.active && !dirty ? 'success' : 'info',
            ),
          ]),
          checking.value
            ? ui('VProgressLinear', { indeterminate: true, color: 'primary', height: 2 })
            : ui('VDivider'),
          ui('VCardText', { class: 'pt-4', style: { overflowY: 'auto', minHeight: 0 } }, body),
          ui('VDivider'),
          ui('VCardActions', { class: 'flex-wrap px-3' }, [
            ui('VBtn', { onClick: () => inspect(true), disabled: checking.value || saving.value }, '重新检查'),
            ui('VSpacer'),
            ui('VBtn', { onClick: () => emit('close'), disabled: saving.value }, '关闭'),
            ui(
              'VBtn',
              {
                onClick: save,
                variant: 'flat',
                color: 'primary',
                loading: saving.value,
                disabled: !data || checking.value || !!error.value || (!dirty && !canDisable),
              },
              canDisable ? '保存并停用' : '保存',
            ),
          ]),
        ])
      }
    },
  }
}
