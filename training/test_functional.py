"""Exercise numerical/serialization APIs without fitting or training models."""
import io
import json

import cloudpickle
import joblib
import numpy as np
import scipy.linalg
from sklearn.feature_extraction.text import HashingVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from threadpoolctl import threadpool_info

matrix = np.array([[3., 1.], [1., 2.]])
solution = scipy.linalg.solve(matrix, [9., 8.])
assert np.allclose(matrix @ solution, [9., 8.])
# Stateless transform: no estimator fit or model training.
vectorizer = HashingVectorizer(n_features=1024, alternate_sign=False)
vectors = vectorizer.transform(["mail security", "mail"])
score = float(cosine_similarity(vectors)[0, 1])
assert np.isclose(score, 2 ** -0.5)
buffer = io.BytesIO()
joblib.dump(matrix, buffer)
buffer.seek(0)
assert np.array_equal(joblib.load(buffer), matrix)
assert np.array_equal(cloudpickle.loads(cloudpickle.dumps(matrix)), matrix)
print(json.dumps({"solution": solution.tolist(), "similarity": score,
                  "threadpools": len(threadpool_info())}))