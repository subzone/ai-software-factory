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
