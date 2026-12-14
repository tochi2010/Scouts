# Guía de uso
1. Abre el dashboard.
2. Importa un MP4/MKV autorizado.
3. Crea el match y asigna RED_1, RED_2, BLUE_1 y BLUE_2.
4. Usa /api/matches/{id}/observations para registrar observaciones; las no confirmadas aparecen en revisión.
5. Resuelve revisiones vía /api/reviews/{id}/resolve.
6. Exporta JSON y CSV desde el botón.

La importación no inventa detecciones. El detector BIOBUZZ entrenado y el OCR de marcador deben añadirse con datos anotados.
