"""Compose a separate fresh8+baseline11 view; retain original producer hashes."""
import copy
import continuation_contract as c
import normal_release_adapter as normal
import roi_authority


def compose(fresh,baseline,*,original_online_sha256,original_producer_sha256,baseline_sha256):
    c.require(fresh.get('kind')=='rainbond-normal-release-fresh-view'
        and fresh.get('original_producer_sha256')==original_producer_sha256
        and fresh.get('cnb_manifest_sha256')==original_online_sha256)
    c.require(baseline.get('kind')=='rainbond-offline-baseline-selection'and baseline.get('image_count')==11
        and baseline.get('platform_images_built')is False and baseline.get('test_recipe_constants_used')is False
        and len(baseline.get('baseline_images',{}))==11 and c.digest(baseline_sha256))
    value={'schema_version':2,'kind':'rainbond-offline-platform-view','test_only':fresh['test_only'],
        'tag':fresh['tag'],'cnb_snapshot':fresh['cnb_snapshot'],'cnb_manifest_sha256':original_online_sha256,
        'original_producer_sha256':original_producer_sha256,'baseline_selection_sha256':baseline_sha256,
        'source_origins':copy.deepcopy(fresh['source_origins']),'images':copy.deepcopy(fresh['images']),
        'baseline_images':copy.deepcopy(baseline['baseline_images']),'fresh_proof':copy.deepcopy(fresh)}
    verify(value);return value


def verify(value):
    c.require(value.get('schema_version')==2 and value.get('kind')=='rainbond-offline-platform-view')
    fresh=value['fresh_proof'];c.require(fresh.get('kind')=='rainbond-normal-release-fresh-view'
        and fresh.get('original_producer_sha256')==value['original_producer_sha256']
        and fresh.get('cnb_manifest_sha256')==value['cnb_manifest_sha256']
        and fresh.get('images')==value['images']and fresh.get('source_origins')==value['source_origins']
        and fresh.get('test_only')is value['test_only']and fresh.get('tag')==value['tag']
        and fresh.get('native_part_count')==16 and fresh.get('registry_ref_count')==15
        and fresh.get('whole_run_promoted_to_success')is False)
    c.require(set(value['images'])==c.ROLES and len(value['baseline_images'])==11
              and not set(value['images'])&set(value['baseline_images']))
    for role,row in value['images'].items():
        c.require(row['source_commit']==value['source_origins'][normal.OWNERS[role]]['commit'])
    return True
