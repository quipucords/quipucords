"""OpenShift Prometheus metrics definitions and utilities."""

OCP_PROMETHEUS_METRICS = {
    "node_metrics": {
        "attributes": [
            "instance",
            "label_node_hyperthread_enabled",
            "package",
        ],
        "query": """
            group by(
                instance,
                label_node_hyperthread_enabled,
                package
            )  (cluster:cpu_core_node_labels)
            """,
    }
}


def retrieve_cluster_metrics(ocp_client, metric, **kwargs):
    """Execute a Prometheus query and return the Cluster metrics.

    Extra keyword arguments (e.g. ``timeout_seconds``) are forwarded to
    ``metrics_query`` so the Prometheus request can enforce a timeout.
    """
    result = []
    for item in ocp_client.metrics_query(metric["query"], **kwargs):
        result_item = {}
        for attr in metric["attributes"]:
            result_item[attr] = item.get(attr, None)
        result.append(result_item)
    return result
