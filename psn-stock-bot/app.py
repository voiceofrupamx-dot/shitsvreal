"""ModelScope *Gradio* Studio entry point (the no-Docker option).

ModelScope runs this file directly on its Gradio base image. It starts the
same monitor threads as the Docker version and serves the status page with
Gradio on port 7860 instead of the plain web server. Settings come from the
same environment variables (see ms_deploy.gradio.json).
"""
import logging
import os

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")
import gradio as gr  # noqa: E402

from psnbot.main import render_status_html, start_bot  # noqa: E402

logging.getLogger("httpx").setLevel(logging.WARNING)

state, denoms, _ = start_bot(serve_http=False)


def page() -> str:
    return render_status_html(state, denoms)


with gr.Blocks(title="PSN stock monitor") as demo:
    view = gr.HTML(page())
    gr.Timer(30).tick(page, outputs=view)

if __name__ == "__main__":
    demo.launch(server_name="0.0.0.0", server_port=int(os.environ.get("PORT", "7860")))
