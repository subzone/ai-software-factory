{{- define "ai-factory.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "ai-factory.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "ai-factory.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: ai-software-factory
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end -}}

{{- define "ai-factory.peerUrlsJson" -}}
{{- $peers := dict -}}
{{- $ns := .Values.namespace -}}
{{- $port := .Values.agentRuntime.port -}}
{{- range $deptName, $dept := .Values.agentRuntime.departments -}}
  {{- if $dept.enabled -}}
    {{- $url := printf "http://ai-factory-%s.%s.svc.cluster.local:%v" $deptName $ns $port -}}
    {{- range $role := $dept.roles -}}
      {{- $_ := set $peers $role $url -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- range $roleName, $cfg := .Values.agentRuntime.dedicatedDeployments -}}
  {{- $url := printf "http://ai-factory-role-%s.%s.svc.cluster.local:%v" $roleName $ns $port -}}
  {{- $_ := set $peers $roleName $url -}}
{{- end -}}
{{- $peers | toJson -}}
{{- end -}}

{{/*
Persistent data volume for a single-writer SQLite workload.
Args: dict "root" $ "name" <pvc-name> "persistence" <persistence values> "wave" <sync wave>
The PVC must share its consumer's sync wave: local-path binds only once a pod
uses it (WaitForFirstConsumer), so an earlier wave would wait on it forever.
*/}}
{{- define "ai-factory.dataPvc" -}}
{{- if .persistence.enabled }}
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {{ .name }}
  namespace: {{ .root.Values.namespace }}
  annotations:
    argocd.argoproj.io/sync-wave: {{ .wave | quote }}
    # Task/thread state lives here: never let a prune delete it.
    argocd.argoproj.io/sync-options: Prune=false
    helm.sh/resource-policy: keep
  labels:
    {{- include "ai-factory.labels" .root | nindent 4 }}
spec:
  accessModes: ["ReadWriteOnce"]
  {{- with (.persistence.storageClass | default .root.Values.storageClass) }}
  storageClassName: {{ . }}
  {{- end }}
  resources:
    requests:
      storage: {{ .persistence.size | default "1Gi" }}
---
{{- end }}
{{- end -}}

{{- define "ai-factory.dataVolumeSource" -}}
{{- if .persistence.enabled }}
persistentVolumeClaim:
  claimName: {{ .name }}
{{- else }}
emptyDir: {}
{{- end }}
{{- end -}}

{{/*
SQLite on a ReadWriteOnce volume: never run two pods at once. Keeps type
RollingUpdate (switching a live Deployment to Recreate is rejected under
client-side apply because the old rollingUpdate defaults stay) but with
maxSurge 0, so the old pod stops before the new one starts.
*/}}
{{- define "ai-factory.dataStrategy" -}}
{{- if .enabled }}
strategy:
  type: RollingUpdate
  rollingUpdate:
    maxSurge: 0
    maxUnavailable: 1
{{- end }}
{{- end -}}
