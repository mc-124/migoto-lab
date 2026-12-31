"""WGSL shaders for the offline HSR-style material preview."""

from __future__ import annotations


SCENE_WGSL = r"""
struct Globals {
    view_proj: mat4x4<f32>,
    camera_pos: vec4<f32>,
    light_dir: vec4<f32>,
    // x = material mode (0 HSR channels, 1 diffuse, 2 lightmap multiply, 3 clay)
    // y = light strength, z = emission strength, w = ambient
    params: vec4<f32>,
};

struct MaterialParams {
    // x = has diffuse, y = has light map, z = has normal map, w = has UV1
    flags: vec4<f32>,
};

@group(0) @binding(0) var<uniform> globals: Globals;
@group(1) @binding(0) var<uniform> material: MaterialParams;
@group(1) @binding(1) var samp: sampler;
@group(1) @binding(2) var tex_diffuse: texture_2d<f32>;
@group(1) @binding(3) var tex_light: texture_2d<f32>;
@group(1) @binding(4) var tex_normal: texture_2d<f32>;

struct VsIn {
    @location(0) position: vec3<f32>,
    @location(1) normal: vec3<f32>,
    @location(2) tangent: vec4<f32>,
    @location(3) uv0: vec2<f32>,
    @location(4) uv1: vec2<f32>,
    @location(5) color: vec4<f32>,
};

struct VsOut {
    @builtin(position) clip: vec4<f32>,
    @location(0) world_pos: vec3<f32>,
    @location(1) normal: vec3<f32>,
    @location(2) tangent: vec3<f32>,
    @location(3) uv0: vec2<f32>,
    @location(4) uv1: vec2<f32>,
    @location(5) color: vec4<f32>,
    @location(6) bitangent_sign: f32,
};

fn safe_normalize(value: vec3<f32>, fallback: vec3<f32>) -> vec3<f32> {
    let length_squared = dot(value, value);
    if (length_squared > 0.0000001) {
        return value * inverseSqrt(length_squared);
    }
    return fallback;
}

@vertex
fn vs_main(input: VsIn) -> VsOut {
    var output: VsOut;
    output.clip = globals.view_proj * vec4<f32>(input.position, 1.0);
    output.world_pos = input.position;
    output.normal = input.normal;
    output.tangent = input.tangent.xyz;
    output.uv0 = input.uv0;
    output.uv1 = input.uv1;
    output.color = input.color;
    output.bitangent_sign = select(1.0, -1.0, input.tangent.w < 0.0);
    return output;
}

// The numeric palette is a preview-only approximation of the game's hidden
// shadow Ramp textures.  It is selected by LightMap.A (material ID), exactly
// like the HSR character shader's ramp row; those game ramp assets are not
// shipped inside a MOD.
fn ramp_palette(row: i32, x: f32) -> vec3<f32> {
    var shadow_colors = array<vec3<f32>, 8>(
        vec3<f32>(0.43, 0.44, 0.51),
        vec3<f32>(0.60, 0.38, 0.34),
        vec3<f32>(0.55, 0.32, 0.28),
        vec3<f32>(0.27, 0.26, 0.32),
        vec3<f32>(0.43, 0.31, 0.18),
        vec3<f32>(0.47, 0.24, 0.29),
        vec3<f32>(0.26, 0.31, 0.45),
        vec3<f32>(0.46, 0.46, 0.48)
    );
    var light_colors = array<vec3<f32>, 8>(
        vec3<f32>(1.00, 1.00, 1.00),
        vec3<f32>(1.00, 0.91, 0.85),
        vec3<f32>(1.00, 0.85, 0.76),
        vec3<f32>(0.92, 0.89, 0.88),
        vec3<f32>(1.00, 0.92, 0.72),
        vec3<f32>(1.00, 0.84, 0.86),
        vec3<f32>(0.86, 0.91, 1.00),
        vec3<f32>(1.00, 0.98, 0.94)
    );
    let index = clamp(row, 0, 7);
    let t = smoothstep(0.08, 0.92, clamp(x, 0.0, 1.0));
    return mix(shadow_colors[index], light_colors[index], t);
}

@fragment
fn fs_main(input: VsOut, @builtin(front_facing) is_front: bool) -> @location(0) vec4<f32> {
    var normal = safe_normalize(input.normal, vec3<f32>(0.0, 1.0, 0.0));
    if (!is_front) {
        normal = -normal;
    }
    let tangent = safe_normalize(input.tangent - normal * dot(input.tangent, normal), vec3<f32>(1.0, 0.0, 0.0));
    let bitangent = safe_normalize(cross(normal, tangent) * input.bitangent_sign, vec3<f32>(0.0, 0.0, 1.0));

    // textureSample calls stay in uniform control flow. Missing textures are
    // represented by white 1x1 views and ignored with material.flags below.
    let normal_sample = textureSample(tex_normal, samp, input.uv0);
    let normal_xy = (normal_sample.rg * 2.0 - 1.0) * 0.85;
    let normal_z = sqrt(max(1.0 - dot(normal_xy, normal_xy), 0.0));
    if (material.flags.z > 0.5) {
        normal = safe_normalize(
            tangent * normal_xy.x + bitangent * normal_xy.y + normal * normal_z,
            normal
        );
    }

    let diffuse = textureSample(tex_diffuse, samp, input.uv0);
    let light_uv = select(input.uv0, input.uv1, material.flags.w > 0.5);
    let light = textureSample(tex_light, samp, light_uv);
    let mode = i32(round(globals.params.x));
    let light_strength = globals.params.y;
    let emission_strength = globals.params.z;
    let ambient = globals.params.w;
    let view_dir = safe_normalize(globals.camera_pos.xyz - input.world_pos, vec3<f32>(0.0, 0.0, 1.0));
    let light_dir = safe_normalize(globals.light_dir.xyz, vec3<f32>(0.0, 0.6, 0.8));
    let half_lambert = clamp(dot(normal, light_dir) * 0.5 + 0.5, 0.0, 1.0);

    if (mode == 1) {
        return vec4<f32>(diffuse.rgb, 1.0);
    }
    if (mode == 2) {
        // Deliberately diagnostic: treat the LightMap as a colour. HSR's
        // LightMap is actually a channel mask map, so this path demonstrates
        // the orange-tinted result that misled many previewers.
        return vec4<f32>(diffuse.rgb * light.rgb, 1.0);
    }
    if (mode == 3) {
        let clay = vec3<f32>(0.72, 0.74, 0.78) * (0.22 + 0.78 * half_lambert * light_strength);
        return vec4<f32>(clay, 1.0);
    }

    // ---- HSR character-style channel material ------------------------------
    // LightMap channels (not RGB-as-colour):
    //   R rim mask, G shadow/AO softness, B specular mask, A ramp material ID.
    let has_light = material.flags.y > 0.5;
    let shade_mask = select(0.82, clamp(light.g, 0.0, 1.0), has_light);
    let ramp_x = clamp(0.15 + 0.85 * clamp(2.0 * half_lambert * mix(0.30, 1.0, shade_mask), 0.0, 1.0), 0.0, 1.0);
    let ramp_row = select(7, i32(floor(clamp(light.a, 0.0, 0.999) * 8.0)), has_light);
    let ramp = ramp_palette(ramp_row, ramp_x);
    var color = diffuse.rgb * ramp * light_strength;
    color += diffuse.rgb * ambient;

    // Stylised specular from LightMap.B; no texture colour is added from the
    // LightMap RGB here. A narrow Blinn lobe gives a soft painted highlight.
    let half_vector = safe_normalize(view_dir + light_dir, view_dir);
    let ndh = max(dot(normal, half_vector), 0.0);
    let spec_term = pow(ndh, 28.0);
    let spec_mask = select(0.0, smoothstep(0.56, 0.95, light.b), has_light);
    color += vec3<f32>(spec_term * spec_mask * 0.22 * light_strength);

    // Rim light: LightMap.R is a mask, Fresnel keeps it on grazing angles.
    let fresnel = pow(1.0 - clamp(dot(normal, view_dir), 0.0, 1.0), 3.0);
    let rim_mask = select(0.0, clamp(light.r, 0.0, 1.0), has_light);
    color += vec3<f32>(1.0, 0.93, 0.86) * fresnel * rim_mask * 0.34 * light_strength;

    // HSR stores glow in Diffuse.A. Keep it subtle so a diffuse texture with
    // alpha=1 (very common) does not wash the whole model out.
    let glow = smoothstep(0.72, 1.0, diffuse.a) * emission_strength;
    color += diffuse.rgb * glow;

    color = max(color, vec3<f32>(0.0));
    // Soft shoulder before the sRGB render target.
    color = color / (1.0 + 0.16 * color);
    return vec4<f32>(color, 1.0);
}
"""
