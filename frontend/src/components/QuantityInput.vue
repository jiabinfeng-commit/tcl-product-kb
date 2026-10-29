<script setup>
const props = defineProps({
  modelValue: { type: Number, required: true },
  min: { type: Number, default: 1 },
  max: { type: Number, default: 99 },
  label: { type: String, default: '数量' },
})
const emit = defineEmits(['update:modelValue'])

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
