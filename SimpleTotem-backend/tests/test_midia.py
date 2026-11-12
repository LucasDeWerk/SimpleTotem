"""Vídeos do modo de espera. Roda com: python -m unittest tests.test_midia -v"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.midia_service import normalizar_videos


class NormalizarVideosTest(unittest.TestCase):
    def test_mapeia_campos_e_preserva_ordem(self):
        dados = {"videos": [
            {"id": 3, "descvideo": "Promo", "url": "https://x/a.mp4", "duracao": 15.5, "ordem": 1},
            {"id": 1, "descvideo": "Combo", "url": "https://x/b.mp4", "duracao": None, "ordem": 2},
        ]}
        self.assertEqual(normalizar_videos(dados), [
            {"id": "3", "nome": "Promo", "url": "https://x/a.mp4", "tamanho_bytes": None},
            {"id": "1", "nome": "Combo", "url": "https://x/b.mp4", "tamanho_bytes": None},
        ])

    def test_vazio_ou_formato_inesperado(self):
        self.assertEqual(normalizar_videos({"videos": []}), [])
        self.assertEqual(normalizar_videos({}), [])
        self.assertEqual(normalizar_videos(None), [])

    def test_ignora_item_sem_url(self):
        self.assertEqual(normalizar_videos({"videos": [{"id": 1, "descvideo": "x"}, "lixo"]}), [])


if __name__ == "__main__":
    unittest.main()
