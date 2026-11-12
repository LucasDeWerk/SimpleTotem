import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { obterVideosEspera, resolverUrlVideo } from '@/services/api'

// Segundos sem toque na tela inicial até começar a tocar os vídeos
const ESPERA_PADRAO_S = Number(import.meta.env.VITE_ESPERA_SEGUNDOS) || 30

const EVENTOS_ATIVIDADE = ['touchstart', 'mousedown', 'mousemove', 'keydown']

/**
 * Modo de espera (vídeos em tela cheia) para a tela inicial.
 * A lista vem de GET /midia/videos a cada vez que o modo vai começar — vídeo novo entra sem reiniciar.
 * Sem vídeos (ou backend fora do ar) nada aparece e a tela fica como sempre foi.
 */
export function useModoEspera({ segundos = ESPERA_PADRAO_S } = {}) {
  const ativo = ref(false)
  const videos = ref([])
  const indice = ref(0)

  let timer = null

  const atual = computed(() => videos.value[indice.value] || null)
  const urlAtual = computed(() => (atual.value ? resolverUrlVideo(atual.value.url) : ''))

  function agendar() {
    clearTimeout(timer)
    timer = setTimeout(iniciar, segundos * 1000)
  }

  async function iniciar() {
    try {
      videos.value = await obterVideosEspera()
    } catch {
      videos.value = []
    }
    if (videos.value.length === 0) {
      agendar() // nada para tocar: tenta de novo depois de outro período ocioso
      return
    }
    indice.value = 0
    ativo.value = true
  }

  /** Qualquer toque: fecha o vídeo e recomeça a contagem. */
  function dispensar() {
    ativo.value = false
    agendar()
  }

  function proximo() {
    indice.value = (indice.value + 1) % videos.value.length
  }

  /** Arquivo que não toca (corrompido, codec): tira da rodada; sem nenhum bom, fecha. */
  function falhou() {
    videos.value = videos.value.filter((_, i) => i !== indice.value)
    if (videos.value.length === 0) {
      dispensar()
      return
    }
    indice.value = indice.value % videos.value.length
  }

  function aoHaverAtividade() {
    if (!ativo.value) agendar() // com o vídeo na tela, quem fecha é o overlay (toque), não o mouse parado
  }

  onMounted(() => {
    EVENTOS_ATIVIDADE.forEach(e => document.addEventListener(e, aoHaverAtividade, { passive: true }))
    agendar()
  })

  onBeforeUnmount(() => {
    EVENTOS_ATIVIDADE.forEach(e => document.removeEventListener(e, aoHaverAtividade))
    clearTimeout(timer)
  })

  return { ativo, videos, indice, urlAtual, dispensar, proximo, falhou, iniciar }
}
