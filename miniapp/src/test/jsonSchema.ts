/**
 * The part of JSON Schema the backend's contract uses, for tests only: no
 * new dependency. Schemas come from Pydantic (`model_json_schema(mode="serialization")`)
 * and from backend/tests/test_api_contract.py.
 *
 * Objects are closed: the backend serializes exactly the fields of its models, so a key
 * the schema does not name is an error too (Pydantic does not write
 * `additionalProperties: false`, the contract means it).
 */

export type Schema = {
  $ref?: string;
  $defs?: Record<string, Schema>;
  anyOf?: Schema[];
  const?: unknown;
  enum?: unknown[];
  type?: "object" | "array" | "string" | "integer" | "number" | "boolean" | "null";
  properties?: Record<string, Schema>;
  required?: string[];
  items?: Schema;
  pattern?: string;
  format?: string;
};

const FORMATS: Record<string, RegExp> = {
  "date-time": /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/,
  date: /^\d{4}-\d{2}-\d{2}$/,
  time: /^\d{2}:\d{2}:\d{2}(\.\d+)?$/,
};

const KNOWN = new Set([
  "$ref",
  "$defs",
  "anyOf",
  "const",
  "enum",
  "type",
  "properties",
  "required",
  "items",
  "pattern",
  "format",
  "title",
  "description",
]);

function typeOf(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  if (typeof value === "number") return Number.isInteger(value) ? "integer" : "number";
  return typeof value;
}

/** The problems of `value` against `schema` ("" path is the root); empty when valid. */
export function validate(schema: Schema, value: unknown, root: Schema = schema, path = "$"): string[] {
  const unknownKeywords = Object.keys(schema).filter((key) => !KNOWN.has(key));
  if (unknownKeywords.length > 0) return [`${path}: unsupported keyword ${unknownKeywords.join(", ")}`];
  if (schema.$ref !== undefined) {
    const name = schema.$ref.replace(/^#\/\$defs\//, "");
    const target = root.$defs?.[name];
    if (target === undefined) return [`${path}: unknown $ref ${schema.$ref}`];
    return validate(target, value, root, path);
  }
  if (schema.anyOf !== undefined) {
    const matches = schema.anyOf.some((option) => validate(option, value, root, path).length === 0);
    return matches ? [] : [`${path}: matches no member of anyOf`];
  }
  const problems: string[] = [];
  if ("const" in schema && value !== schema.const) problems.push(`${path}: not ${String(schema.const)}`);
  if (schema.enum !== undefined && !schema.enum.includes(value)) problems.push(`${path}: not in enum`);
  if (schema.type !== undefined) {
    const actual = typeOf(value);
    const fits = actual === schema.type || (schema.type === "number" && actual === "integer");
    if (!fits) return [...problems, `${path}: ${actual} instead of ${schema.type}`];
  }
  if (typeof value === "string") {
    if (schema.pattern !== undefined && !new RegExp(schema.pattern, "u").test(value)) {
      problems.push(`${path}: does not match ${schema.pattern}`);
    }
    if (schema.format !== undefined) {
      const format = FORMATS[schema.format];
      if (format === undefined) problems.push(`${path}: unsupported format ${schema.format}`);
      else if (!format.test(value)) problems.push(`${path}: not a ${schema.format}`);
    }
  }
  if (schema.type === "array" && Array.isArray(value) && schema.items !== undefined) {
    const items = schema.items;
    value.forEach((item, index) => problems.push(...validate(items, item, root, `${path}[${index}]`)));
  }
  if (schema.type === "object" && typeof value === "object" && value !== null) {
    const object = value as Record<string, unknown>;
    const properties = schema.properties ?? {};
    for (const key of schema.required ?? []) {
      if (!(key in object)) problems.push(`${path}.${key}: missing`);
    }
    for (const [key, item] of Object.entries(object)) {
      const property = properties[key];
      if (property === undefined) problems.push(`${path}.${key}: not in the schema`);
      else problems.push(...validate(property, item, root, `${path}.${key}`));
    }
  }
  return problems;
}
