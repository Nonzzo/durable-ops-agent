# Decisions

## 1. kind for the local cluster
It writes to a kubeconfig inside the project, its Kubernetes version is pinned by digest, and the same cluster can run
in CI. OrbStack's built-in cluster is lighter, but adds itself to the user's own kubeconfig.

## 2. The code checks three things before touching a cluster
An allowlisted context name, an API server on loopback with no proxy, and the ID of the namespace that `make up`
created. A context name alone is only a label.

## 3. Rollbacks will name the exact pod template, not a revision number
Milestone 0 showed that a restored revision gets a new number, so retrying `--to-revision=1` fails after it worked.

## 4. The idempotency key and the change will be one API write, not `kubectl rollout undo`
`undo` replaces the Deployment's annotations with those saved on the old ReplicaSet. We set an annotation, ran `undo`,
and it was gone.

## 5. Approval will cover a hash of the relevant spec, not `resourceVersion`
`resourceVersion` also changes on status updates, so a crashing service would keep invalidating its own approval. It
is still the right guard for the final write.

## 6. The crash matrix will compare three agents
Naive, Temporal with a plain `undo`, and Temporal with safe actions. The middle one tests whether Temporal alone is
enough.

## Known limit
The agent can patch Deployments in its namespace. That permission also allows changing an image or mounting a secret,
so it is broader than "roll back, scale, restart". To be narrowed with an admission policy, or stated in the teardown.
