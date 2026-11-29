"""SR-03 rerank, GUIDE section 3 D2: Reranker using yes/no token probabilities from the Qwen3-Reranker causal language model family.
This differs from Haystack's default cross-encoder ranker, so it is a separate @component. Real model loading/validation: M12; tests use the deterministic tests/mocks/embedder.py substitute."""
import dataclasses

from haystack import Document, component

SYSTEM = ('Judge whether the Document meets the requirements based on the Query and the Instruct provided. '
          'Note that the answer can only be "yes" or "no".')
INSTRUCTION = "Given a search query, retrieve relevant passages that answer the query"


@component
class YesNoReranker:
    """SR-03: run(query, documents, top_k) -> documents sorted by descending P(yes)."""

    def __init__(self, model: str = "Qwen/Qwen3-Reranker-0.6B", device: str | None = None, max_length: int = 8192, batch_size: int = 8):
        """GUIDE section 3 D2: Model name is configured; warm_up() loads weights."""
        self.model_name = model
        self.device = device
        self.max_length = max_length
        self.batch_size = batch_size
        self._tok = self._model = None

    def warm_up(self) -> None:
        """M12: Load tokenizer/model and yes/no token IDs."""
        if self._model is not None:
            return
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self._tok = AutoTokenizer.from_pretrained(self.model_name, padding_side="left")
        self._model = AutoModelForCausalLM.from_pretrained(self.model_name).eval()
        if self.device:
            self._model = self._model.to(self.device)
        self._yes = self._tok.convert_tokens_to_ids("yes")
        self._no = self._tok.convert_tokens_to_ids("no")
        self._prefix = f"<|im_start|>system\n{SYSTEM}<|im_end|>\n<|im_start|>user\n"
        self._suffix = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"

    def _scores(self, query: str, texts: list) -> list:
        import torch

        out = []
        for i in range(0, len(texts), self.batch_size):
            pairs = [f"{self._prefix}<Instruct>: {INSTRUCTION}\n<Query>: {query}\n<Document>: {t}{self._suffix}" for t in texts[i:i + self.batch_size]]
            enc = self._tok(pairs, padding=True, truncation=True, max_length=self.max_length, return_tensors="pt").to(self._model.device)
            with torch.no_grad():
                logits = self._model(**enc).logits[:, -1, :]
            pair = torch.stack([logits[:, self._no], logits[:, self._yes]], dim=1)
            out += torch.nn.functional.log_softmax(pair, dim=1)[:, 1].exp().tolist()
        return out

    @component.output_types(documents=list[Document])
    def run(self, query: str, documents: list[Document], top_k: int | None = None):
        """SR-03: Rescore and sort with reranker scores."""
        self.warm_up()
        scored = [dataclasses.replace(d, score=float(s)) for d, s in zip(documents, self._scores(query, [d.content or "" for d in documents]))]
        ranked = sorted(scored, key=lambda d: -d.score)
        return {"documents": ranked[:top_k] if top_k else ranked}
