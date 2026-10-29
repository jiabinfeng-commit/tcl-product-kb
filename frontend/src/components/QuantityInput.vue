<script setup>
// 数量步进器：受控组件，用 v-model 绑定当前数量。
// props:
//   modelValue  当前数量（必填）
//   min/max     允许范围，默认 1–99
//   label       无障碍名称，用作 aria-label 前缀
const props = defineProps({
  modelValue: { type: Number, required: true },
  min: { type: Number, default: 1 },
  max: { type: Number, default: 99 },
  label: { type: String, default: '数量' },
})
const emit = defineEmits(['update:modelValue'])

/**
 * 归一化并回传新数量：夹在 [min, max] 内，
 * 非数字（清空输入框等）退回 min，避免把 NaN 传给父组件。
 */
function set(value) {
  const next = Math.max(props.min, Math.min(props.max, Number(value) || props.min))
  emit('update:modelValue', next)
}
</script>

<template>
  <div class="quantity-input" role="group" :aria-label="label">
    <button type="button" :disabled="modelValue <= min" :aria-label="`减少${label}`" @click="set(modelValue - 1)">
      −
    </button>
    <input
      type="number"
      :value="modelValue"
      :min="min"
      :max="max"
      :aria-label="label"
      inputmode="numeric"
      @change="set($event.target.value)"
    />
    <button type="button" :disabled="modelValue >= max" :aria-label="`增加${label}`" @click="set(modelValue + 1)">
      +
    </button>
  </div>
</template>
