# Usage: ruby run_fake.rb <generated script> [table:id,table:id ...]
# Loads the generated script against the fake ICM and prints one line "FAKE_SUMMARY {json}".
require 'json'
require_relative 'fake_icm'

script = File.expand_path(ARGV[0])
net = FakeNet.new
unless ENV['FAKE_NO_NETWORK']
  WSApplication.network = net
end
(ARGV[1] || '').split(',').each do |spec|
  table, id = spec.split(':', 2)
  next if id.nil?
  # sentinel value: a modified existing object would not keep it
  net.seed(table, id, 'node_id' => id, 'ground_level' => 99.0, 'node_type' => 'Outfall')
end
WSApplication.script_path = script
load script

summary = { 'created' => {}, 'seeded' => {}, 'scenarios' => net.scenarios, 'current' => net.current,
            'committed' => net.committed, 'rolled_back' => net.rolled_back, 'begun' => net.begun,
            'units' => WSApplication.units_value, 'point_array_lengths' => {}, 'fields' => {} }
net.tables.each do |table, rows|
  summary['created'][table] = rows.select { |_, r| r.created }.keys.sort
  summary['seeded'][table] = rows.reject { |_, r| r.created }.map { |id, r| [id, r.writes, r['ground_level']] }
  rows.each do |id, r|
    next unless r.created
    pa = r['point_array']
    summary['point_array_lengths']["#{table}:#{id}"] = pa.length if pa
    summary['fields']["#{table}:#{id}"] = r.fields
  end
end
summary['messages'] = (WSApplication.messages || []).length
puts "FAKE_SUMMARY #{JSON.generate(summary)}"
