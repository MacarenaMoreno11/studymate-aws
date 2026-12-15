# StudyMate 🎓

**Copiloto de estudio con IA**: convierte tus apuntes (PDF, DOCX, TXT o fotos) en resúmenes por capítulo, explicaciones por nivel, flashcards, exámenes y un plan de estudio, y **detecta los conceptos que todavía no entendés** para generar ejercicios de refuerzo específicos.

Proyecto para la **Hackathon AWS desde cero (Código Facilito × AWS)** · Equipo Individual N170 · Reto 1: Copilotos inteligentes.

🔗 **Demo online:** https://3m3iaitgvcsg5oeksd3q7oe4pq0ypkvw.lambda-url.us-east-2.on.aws
🎥 **Video:** _(pegar link)_

## Funciones
- Subida de PDF, DOCX, TXT y fotos del cuaderno (OCR con Textract)
- Resumen automático por capítulo, con lecciones completables
- Explicaciones adaptadas: simple, intermedio, avanzado
- Flashcards y exámenes personalizados, con corrección y explicación
- Preguntas abiertas corregidas por IA
- **Tutor por chat que responde solo con tus apuntes** (y avisa cuando no encuentra la respuesta)
- **Detector de lagunas** (dominado / en progreso / débil / pendiente) + ejercicios de refuerzo progresivos
- Calendario inteligente hasta la fecha del examen, que prioriza lo débil
- Puntos por horas estudiadas (100 pts/h), racha, nivel y logros
- Asistente con voz (Amazon Polly) y dictado por micrófono

## Arquitectura
```
Navegador (HTML/CSS/JS) ──HTTPS──> Lambda Function URL ──> AWS Lambda (Python 3.12)
                                                   ├─ Amazon Bedrock (Nova Lite, API Converse)
                                                   ├─ Amazon Textract (OCR de fotos)
                                                   ├─ Amazon Polly (voz)
                                                   ├─ Amazon S3 (archivos subidos)
                                                   ├─ Amazon DynamoDB (perfil, apuntes, progreso)
                                                   └─ IAM + CloudWatch
```
Una sola función Lambda sirve la web y la API (`/api/*`). Hay un límite diario de llamadas a la IA para controlar costos.

## Estado actual (transparencia)
La infraestructura está **desplegada y funcionando en AWS** (Lambda con URL pública, S3, DynamoDB, IAM, CloudWatch). El código que llama a **Amazon Bedrock (Nova Lite), Textract y Polly** está escrito y listo.

Durante el hackathon la cuenta AWS usada (plan gratuito, cuenta nueva) tenía las cuotas de Bedrock para Nova Lite en **0** (`ThrottlingException: Too many tokens per day`). Se solicitó el aumento de cuota a AWS Support (caso abierto), que no fue resuelto antes del cierre. Por eso, cuando Bedrock rechaza la llamada, la interfaz lo avisa claramente (`BEDROCK SIN CUPO · DATOS DE EJEMPLO`) y muestra un apunte de ejemplo para poder recorrer todas las pantallas. **Las respuestas de IA que se ven en ese modo son datos de ejemplo, no generadas en vivo.** Apenas AWS libere el cupo, la misma app usa la IA real sin cambios.

## Despliegue
Opción A, sin instalar nada: en la consola de AWS abrir **CloudShell** (región us-east-2), subir el zip del proyecto y ejecutar:
```bash
unzip -o StudyMate-proyecto.zip && cd studymate && pip3 install boto3 && python3 deploy.py
```
Opción B, desde tu computadora:
```bash
brew install awscli uv
aws login
uv run --with boto3 python deploy.py     # crea todo y muestra la URL pública
uv run --with boto3 python destroy.py    # borra todo al terminar
```
Abrir `app/index.html?demo` en el navegador muestra la interfaz con datos de ejemplo, sin AWS.

## Próximos pasos
Login con Amazon Cognito, API Gateway, mapa visual de conocimientos, repetición espaciada, app móvil con Amplify.

> Usar solo datos de prueba o públicos.
