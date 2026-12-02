<script setup>
import {computed, onMounted, ref} from 'vue'
import {getUrl} from '@/utilities/fetch.js'
import {DashboardConfigurationStore} from '@/stores/DashboardConfigurationStore.js'

const store = DashboardConfigurationStore()
const loaded = ref(null), form = ref(null), csrf = ref('')
const error = ref(''), notice = ref(''), busy = ref(false)
const units = [
  {value: 1, label: 'Seconds'}, {value: 60, label: 'Minutes'},
  {value: 3600, label: 'Hours'}, {value: 86400, label: 'Days'}
]
const duration = seconds => {
  const scale = units.findLast(unit => seconds % unit.value === 0).value
  return {count: seconds / scale, scale}
}
const seconds = value => value.count * value.scale
const sourceStatus = computed(() => ({
  unconfigured: 'Direct connections',
  configured: 'Direct connections and configured GRE source',
  connected: 'Direct connections and verified GRE source',
  unreachable: 'Direct connections. GRE source unavailable.',
  invalid: 'Direct connections. Check the GRE source setup.'
}[loaded.value?.origin] || 'Direct connections'))

async function request(method, body) {
  const response = await fetch(getUrl('/api/ui/speed/sharing'), {
    method, credentials: 'same-origin',
    headers: body ? {'Content-Type': 'application/json', 'X-Speed-CSRF': csrf.value} : {},
    body: body ? JSON.stringify(body) : undefined
  })
  const result = await response.json()
  if (!response.ok || !result.status) throw new Error(result.message || 'Could not load sharing controls')
  csrf.value = result.csrf
  loaded.value = result.data
  const p = result.data.policy
  form.value = {
    mode: p.mode, switches: p.switches,
    switch_window: duration(p.switch_window), quiet: duration(p.quiet),
    stages: p.stages.map(stage => ({
      incidents: stage.incidents, window: duration(stage.window), duration: duration(stage.duration)
    }))
  }
}

async function change(method, body) {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    await request(method, body)
    if (method === 'POST') notice.value = 'Sharing settings saved.'
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

function save() {
  const f = form.value
  return change('POST', {
    revision: loaded.value.revision,
    policy: {
      mode: f.mode, switches: f.switches,
      switch_window: seconds(f.switch_window), quiet: seconds(f.quiet),
      stages: f.stages.map(stage => ({
        incidents: stage.incidents, window: seconds(stage.window), duration: seconds(stage.duration)
      }))
    }
  })
}

onMounted(() => {
  if (store.getActiveCrossServer()) {
    error.value = 'Sign in directly to this server to manage sharing controls.'
  } else {
    change('GET')
  }
})
</script>

<template>
  <section class="card rounded-3">
    <div class="card-header">
      <h6 class="my-2">Sharing Control</h6>
    </div>
    <div class="card-body">
      <p v-if="error" class="text-danger mb-2" role="status">{{ error }}</p>
      <button v-if="error && !busy && !store.getActiveCrossServer()" class="btn btn-outline-secondary btn-sm mb-3"
              type="button" @click="change('GET')">Reload settings</button>
      <p v-if="notice" class="text-success mb-2" role="status">{{ notice }}</p>
      <p v-if="busy && !form" class="mb-0" role="status">Loading sharing controls…</p>
      <form v-if="form" @submit.prevent="save">
        <fieldset :disabled="busy" class="d-flex flex-column gap-3">
          <div class="row g-3">
            <label class="col-sm-8 col-md-5 d-flex flex-column gap-1">
              Mode
              <select v-model="form.mode" class="form-select">
                <option value="off">Off</option>
                <option value="observe">Remember only</option>
                <option value="enforce">Apply temporary blocks</option>
              </select>
            </label>
            <label class="col-sm-4 col-md-3 d-flex flex-column gap-1">
              IP switches
              <input v-model.number="form.switches" class="form-control" type="number" step="1" min="2" max="64" required>
            </label>
          </div>
          <div class="row g-3">
            <div v-for="field in [{key: 'switch_window', label: 'Switch window'}, {key: 'quiet', label: 'Quiet time'}]"
                 :key="field.key" class="col-sm-6">
              <label :for="'sharing-' + field.key" class="form-label">{{ field.label }}</label>
              <div class="input-group">
                <input :id="'sharing-' + field.key" v-model.number="form[field.key].count" class="form-control"
                       type="number" step="1" min="1" required>
                <select v-model.number="form[field.key].scale" class="form-select" :aria-label="field.label + ' unit'">
                  <option v-for="unit in units" :key="unit.value" :value="unit.value">{{ unit.label }}</option>
                </select>
              </div>
            </div>
          </div>
          <p class="small text-muted mb-0">An account has one incident when it repeatedly switches back to an earlier public IP. After quiet time, it can count as a new incident. {{ sourceStatus }}</p>
          <div class="d-flex flex-column gap-2">
            <fieldset v-for="(stage, index) in form.stages" :key="index" class="border rounded-3 px-3 pb-3">
              <legend class="float-none w-auto fs-6 px-1 mb-0">Stage {{ index + 1 }}</legend>
              <div class="row g-2 align-items-end">
                <label class="col-sm-3 col-lg-2 d-flex flex-column gap-1">
                  Incidents
                  <input v-model.number="stage.incidents" class="form-control" type="number" step="1" min="1" max="100" required>
                </label>
                <div v-for="field in [{key: 'window', label: 'Within'}, {key: 'duration', label: 'Block for'}]"
                     :key="field.key" class="col-sm">
                  <label :for="'sharing-' + field.key + '-' + index" class="form-label mb-1">{{ field.label }}</label>
                  <div class="input-group">
                    <input :id="'sharing-' + field.key + '-' + index" v-model.number="stage[field.key].count"
                           class="form-control" type="number" step="1" min="1" required>
                    <select v-model.number="stage[field.key].scale" class="form-select" :aria-label="field.label + ' unit'">
                      <option v-for="unit in units" :key="unit.value" :value="unit.value">{{ unit.label }}</option>
                    </select>
                  </div>
                </div>
                <div class="col-sm-auto">
                  <button type="button" class="btn btn-outline-secondary" :disabled="form.stages.length === 1"
                          :aria-label="'Remove stage ' + (index + 1)" @click="form.stages.splice(index, 1)">Remove</button>
                </div>
              </div>
            </fieldset>
          </div>
          <p class="small text-muted mb-0">Later stages start after the previous block. The last stage repeats until its window ends.</p>
          <div class="d-flex gap-2">
            <button type="button" class="btn btn-outline-secondary" :disabled="form.stages.length >= 8"
                    @click="form.stages.push({incidents: 1, window: duration(86400), duration: duration(7200)})">Add stage</button>
            <button type="submit" class="btn btn-primary">{{ busy ? 'Saving…' : 'Save settings' }}</button>
          </div>
        </fieldset>
      </form>
    </div>
  </section>
</template>
