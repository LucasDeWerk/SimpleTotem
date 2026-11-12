<template>
  <!-- fecha no click (e não no pointerdown): o toque termina aqui e não vaza para o botão de baixo -->
  <div class="attract" @click.stop.prevent="$emit('dismiss')">
    <!-- :key força um <video> novo a cada arquivo; com um só vídeo, loop nativo -->
    <video
      :key="src"
      class="attract-video"
      :src="src"
      :loop="single"
      autoplay
      muted
      playsinline
      @ended="$emit('ended')"
      @error="$emit('error')"
    ></video>
    <p class="attract-hint">{{ message }}</p>
  </div>
</template>

<script setup>
defineProps({
  src: { type: String, required: true },
  single: { type: Boolean, default: false },
  message: { type: String, default: '' },
})

defineEmits(['dismiss', 'ended', 'error'])
</script>

<style scoped>
.attract {
  position: fixed;
  inset: 0;
  z-index: 9999;
  background: #000;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: none;
}

.attract-video {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.attract-hint {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 8%;
  margin: 0;
  text-align: center;
  color: #fff;
  font-size: clamp(1.5rem, 4vw, 2.75rem);
  font-weight: 700;
  text-shadow: 0 2px 12px rgba(0, 0, 0, 0.7);
  animation: attract-pulse 2s ease-in-out infinite;
  pointer-events: none;
}

@keyframes attract-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.45; }
}
</style>
