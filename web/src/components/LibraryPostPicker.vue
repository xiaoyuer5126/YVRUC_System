<!-- 资料库里勾岗位：可见范围的「指定岗位」和志愿者上传设置共用。
     按岗位名分组：同名的几班（物品组逸夫楼前的四个时段）收在一个岗位名下，组名前的
     勾选框一次勾整组，下面每班一行写时段；只有一班的岗位一行写完「岗位名 时段」。
     竖排、列表超过一屏高就在框里滚动，手机上时段放不下时换行。 -->
<template>
  <div class="pp">
    <div v-for="g in groups" :key="g.name" class="grp">
      <el-checkbox v-if="g.items.length === 1" :model-value="has(g.items[0].id)"
                   class="row" @change="v => toggle([g.items[0].id], v)">
        <span class="nm">{{ g.name }}</span>
        <span class="tm">{{ g.items[0].time_text }}</span>
      </el-checkbox>
      <template v-else>
        <el-checkbox :model-value="allOf(g)" :indeterminate="someOf(g) && !allOf(g)" class="row"
                     @change="v => toggle(g.items.map(p => p.id), v)">
          <span class="nm">{{ g.name }}</span>
          <span class="tm">{{ t('{0} 个时段', [g.items.length]) }}</span>
        </el-checkbox>
        <div class="subs">
          <el-checkbox v-for="p in g.items" :key="p.id" :model-value="has(p.id)" class="row"
                       @change="v => toggle([p.id], v)">
            <span class="tm-main">{{ p.time_text }}</span>
          </el-checkbox>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { t } from '../i18n'

const props = defineProps({
  modelValue: { type: Array, default: () => [] },
  options: { type: Array, default: () => [] },
})
const emit = defineEmits(['update:modelValue'])

// 组按岗位第一次出现的先后排，组内按场次先后（接口已排好）
const groups = computed(() => {
  const m = new Map()
  for (const p of props.options) {
    if (!m.has(p.name)) m.set(p.name, { name: p.name, items: [] })
    m.get(p.name).items.push(p)
  }
  return [...m.values()]
})

const picked = computed(() => new Set(props.modelValue))  // vuecheck: script-only
function has(id) { return picked.value.has(id) }
function allOf(g) { return g.items.every(p => has(p.id)) }
function someOf(g) { return g.items.some(p => has(p.id)) }

// 保持勾选的先后：新勾的接在后面，取消的拿掉
function toggle(ids, on) {
  const out = props.modelValue.filter(id => !ids.includes(id))
  if (on) out.push(...ids)
  emit('update:modelValue', out)
}
</script>

<style scoped>
.pp { max-height: 320px; overflow-y: auto; margin: 4px 0 8px 24px;
      display: flex; flex-direction: column; gap: 4px; }
.subs { display: flex; flex-direction: column; margin-left: 24px; }
.row { height: auto; min-height: 24px; margin-right: 0; align-items: flex-start; white-space: normal; }
.row :deep(.el-checkbox__input) { margin-top: 4px; }
.row :deep(.el-checkbox__label) { line-height: 1.5; }
.nm { margin-right: 8px; }
.tm { font-size: 12px; color: var(--el-text-color-secondary); }
.tm-main { font-size: 13px; }
</style>
