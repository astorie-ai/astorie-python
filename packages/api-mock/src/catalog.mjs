// Model catalog served by the mock.
//
// The two demo models come straight from the contract examples
// (docs/api-platform/API_V0_1_EXAMPLES.json, case `model_catalog_synthetic`), so they
// follow the contract file whenever it changes. The two launch SKUs are added so SDK
// and console examples can use real model names. Their prices and schemas are
// placeholders, not approved offers or verified provider limits.
import { readFileSync } from 'node:fs';

const EXAMPLES_URL = new URL('../../../docs/api-platform/API_V0_1_EXAMPLES.json', import.meta.url);

export function loadExamples() {
  return JSON.parse(readFileSync(EXAMPLES_URL, 'utf8'));
}

const mediaReference = {
  type: 'object',
  description: 'Exactly one of file_id or url (public https, no credentials).',
  'x-media-reference': true,
};

const LAUNCH_SKUS = [
  {
    id: 'google/nano-banana-2',
    name: 'Nano Banana 2',
    model_revision: 'rev_mock_nano_banana_2',
    sku_id: 'sku_mock_nano_banana_2',
    media_type: 'image',
    status: 'available',
    capability_version: 'cap_draft_e75cd25dbff713e1',
    operations: ['text_to_image', 'image_to_image'],
    input_schema: {
      type: 'object',
      properties: {
        operation: { type: 'string', enum: ['text_to_image', 'image_to_image'] },
        prompt: { type: 'string', minLength: 1 },
        aspect_ratio: { type: 'string' },
        resolution: { type: 'string', enum: ['1K', '2K', '4K'] },
        output_count: { type: 'integer', minimum: 1, maximum: 4 },
        output_format: { type: 'string', enum: ['png', 'jpeg', 'webp'] },
        images: { type: 'array', items: mediaReference },
      },
      required: ['prompt'],
      additionalProperties: true,
    },
    output_count: 1,
    pricing: { currency: 'USD', unit: 'output', amount: '0.080000', price_version: 'price_mock_nano_banana_2' },
    policy_version: 'policy_mock_1',
  },
  {
    id: 'bytedance/seedance-2.0-fast',
    name: 'Seedance 2.0 Fast',
    model_revision: 'rev_mock_seedance_2_fast',
    sku_id: 'sku_mock_seedance_2_fast',
    media_type: 'video',
    status: 'available',
    capability_version: 'cap_draft_19161a2737ea3156',
    operations: ['text_to_video', 'image_to_video'],
    input_schema: {
      type: 'object',
      properties: {
        operation: { type: 'string', enum: ['text_to_video', 'image_to_video'] },
        prompt: { type: 'string', minLength: 1 },
        aspect_ratio: { type: 'string' },
        duration_seconds: { type: 'integer', minimum: 1 },
        images: { type: 'array', items: mediaReference },
      },
      required: ['prompt'],
      additionalProperties: true,
    },
    output_count: 1,
    pricing: { currency: 'USD', unit: 'output', amount: '0.600000', price_version: 'price_mock_seedance_2_fast' },
    policy_version: 'policy_mock_1',
  },
];

function profileSlug(id) {
  return id.replaceAll('/', '-');
}

// The contract catalog shows only public fields (CatalogModel). The mock still needs each
// demo model's SKU and price version to quote and charge jobs the way the examples do.
const DEMO_COMMERCIAL = {
  'demo/image-v1': {
    sku_id: 'sku_demo_image_1',
    media_type: 'image',
    output_count: 1,
    pricing: { currency: 'USD', unit: 'output', amount: '0.100000', price_version: 'price_demo_image_1' },
    policy_version: 'policy_demo_d0105_1',
  },
  'demo/video-v1': {
    sku_id: 'sku_demo_video_1',
    media_type: 'video',
    output_count: 1,
    pricing: { currency: 'USD', unit: 'output', amount: '0.500000', price_version: 'price_demo_video_1' },
    policy_version: 'policy_demo_d0105_1',
  },
};

export function loadCatalog(examples = loadExamples()) {
  const catalogCase = examples.cases.find((c) => c.id === 'model_catalog_synthetic');
  const demo = (catalogCase ? catalogCase.response.example.value.data : []).map((m) => ({ ...DEMO_COMMERCIAL[m.id], ...m }));
  return [...demo, ...LAUNCH_SKUS].map((m) => ({ ...m, profile_slug: m.profile_slug ?? profileSlug(m.id) }));
}

/** GET /v1/capabilities `model`: the contract's Model fields only. */
export function capabilitiesModel(m) {
  const optional = Object.fromEntries(
    ['capability_version', 'operations', 'profile_slug', 'capabilities', 'profiles'].filter((k) => m[k] !== undefined).map((k) => [k, m[k]]),
  );
  return {
    id: m.id,
    model_revision: m.model_revision,
    sku_id: m.sku_id ?? null,
    media_type: m.media_type,
    status: m.status ?? (m.enabled === false ? 'paused' : 'available'),
    input_schema: m.input_schema,
    output_count: m.output_count,
    pricing: m.pricing ?? null,
    policy_version: m.policy_version,
    ...optional,
  };
}

/** GET /v1/models entry: the contract's CatalogModel fields only. */
export function publicModel(m) {
  const { currency, amount, unit } = m.pricing ?? {};
  return {
    id: m.id,
    model_revision: m.model_revision,
    name: m.name ?? m.id,
    description: m.description ?? null,
    type: m.type ?? m.media_type,
    enabled: m.enabled ?? true,
    input_schema: m.input_schema ?? null,
    output_schema: m.output_schema ?? null,
    price: m.price !== undefined ? m.price : { currency, amount, unit },
  };
}
