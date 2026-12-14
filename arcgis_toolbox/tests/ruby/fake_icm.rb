# Strict fake of the ICM Ruby API subset used by wwnet_icm_import.rb (tests only; modern Ruby allowed).
# Env: FAKE_ICM_UI, FAKE_ICM_REJECT_FIELDS, FAKE_ICM_EXISTING_NETWORK, FAKE_ICM_EXISTING_GROUP, FAKE_ICM_DUMP.
require 'json'

module FakeICM
  NODE = %w[node_id node_type system_type x y ground_level flood_level flood_type chamber_floor chamber_area
            shaft_area asset_id notes] + (1..7).map { |i| "user_text_#{i}" }
  CONDUIT = %w[us_node_id link_suffix ds_node_id system_type us_invert ds_invert conduit_length shape conduit_width
               conduit_height solution_model us_headloss_type ds_headloss_type roughness_type bottom_roughness_CW
               top_roughness_CW bottom_roughness_HW top_roughness_HW asset_id notes point_array] +
            (1..6).map { |i| "user_text_#{i}" }
  PUMP = %w[us_node_id link_suffix ds_node_id system_type link_type switch_on_level switch_off_level discharge
            head_discharge_id notes] + (1..3).map { |i| "user_text_#{i}" }
  SUB = %w[subcatchment_id node_id system_type total_area contributing_area connectivity population
           wastewater_profile trade_flow trade_profile additional_foul_flow x y boundary_array notes
           user_text_1 user_text_2] + (1..4).map { |i| "user_number_#{i}" }
  HD = %w[head_discharge_id HDP_table]
  FIELDS = { 'hw_node' => NODE, 'hw_conduit' => CONDUIT, 'hw_pump' => PUMP, 'hw_subcatchment' => SUB,
             'hw_head_discharge' => HD }.freeze

  Validation = Struct.new(:type, :code, :object_type, :object_id, :field, :message)

  def self.rejected
    ENV.fetch('FAKE_ICM_REJECT_FIELDS', '').split(',').map(&:strip).reject(&:empty?)
  end

  class BlobRow < Hash
    def []=(k, v)
      raise ArgumentError, "blob field #{k} not in HDP_table" unless %w[head discharge].include?(k)
      super
    end
  end

  class Blob
    attr_reader :rows, :written
    def initialize
      @rows = []
      @written = false
    end

    def length=(n)
      @rows = Array.new(n) { BlobRow.new }
    end

    def length
      @rows.length
    end

    def [](i)
      raise IndexError, "blob row #{i} out of range" if i < 0 || i >= @rows.length
      @rows[i]
    end

    def write
      @written = true
    end
  end

  class RowObject
    attr_reader :table, :values, :blob

    def initialize(net, table)
      @net = net
      @table = table
      @values = {}
      @blob = nil
    end

    def check(field)
      unless FIELDS[@table].include?(field)
        raise ArgumentError, "field '#{field}' is not in table #{@table}"
      end
      if FakeICM.rejected.include?("#{@table}.#{field}")
        raise ArgumentError, "field '#{field}' of #{@table} rejected by the fake"
      end
    end

    def []=(field, value)
      check(field)
      raise ArgumentError, 'HDP_table cannot be assigned' if field == 'HDP_table'
      @values[field] = value
    end

    def [](field)
      check(field)
      return (@blob ||= Blob.new) if field == 'HDP_table'
      @values[field]
    end

    def write
      %w[node_id us_node_id].each do |k|
        raise 'row refused by the fake: BAD id' if @values[k] == 'BAD'
      end
      @net.store(self)
    end
  end

  class Network
    attr_reader :rows, :events

    def initialize
      @rows = Hash.new { |h, k| h[k] = [] }
      @mark = nil
      @events = []
    end

    def transaction_begin
      @mark = @rows.keys.map { |t| [t, @rows[t].length] }.to_h
      @events << 'begin'
    end

    def transaction_commit
      @mark = nil
      @events << 'commit'
    end

    def transaction_rollback
      mark = @mark || {}
      @rows.keys.each { |t| @rows[t] = @rows[t].first(mark[t] || 0) }
      @mark = nil
      @events << 'rollback'
    end

    def new_row_object(table)
      raise ArgumentError, "unknown table #{table}" unless FIELDS.key?(table)
      RowObject.new(self, table)
    end

    def store(ro)
      @rows[ro.table] << ro
    end

    def row_objects(table)
      @rows[table].dup
    end

    def validate(_scenario)
      nodes = @rows['hw_node'].map { |r| r.values['node_id'] }
      out = []
      touched = {}
      (@rows['hw_conduit'] + @rows['hw_pump']).each do |l|
        id = "#{l.values['us_node_id']}.#{l.values['link_suffix']}"
        %w[us_node_id ds_node_id].each do |k|
          n = l.values[k]
          touched[n] = true
          next if nodes.include?(n)
          out << Validation.new('error', 101, l.table == 'hw_pump' ? 'Pump' : 'Conduit', id, k,
                                "node #{n} does not exist")
        end
      end
      nodes.each do |n|
        out << Validation.new('warning', 202, 'Node', n, '', 'node has no links') unless touched[n]
      end
      out << Validation.new('information', 303, 'Network', '', 'x', 'odd, text with "quotes" and comma')
      out
    end
  end

  class ModelObject
    attr_reader :name, :type, :children, :net, :commits

    def initialize(type, name)
      @type = type
      @name = name
      @children = []
      @commits = []
      @net = nil
    end

    def new_model_object(type, name)
      raise ArgumentError, "#{name} already exists" if @children.any? { |c| c.name == name }
      c = ModelObject.new(type, name)
      @children << c
      c
    end

    def open
      @net ||= Network.new
    end

    def commit(comment)
      @commits << comment
    end
  end

  class Database
    attr_reader :path, :roots

    def initialize(path)
      @path = path
      @roots = []
      g = ENV['FAKE_ICM_EXISTING_GROUP']
      @roots << ModelObject.new('Model Group', g) if g && !g.empty?
    end

    def find_root_model_object(type, name)
      grp = @roots.find { |r| r.type == type && r.name == name }
      prefill(grp) if grp
      grp
    end

    def new_model_object(type, name)
      g = ModelObject.new(type, name)
      @roots << g
      prefill(g)
      g
    end

    def prefill(group)
      ex = ENV['FAKE_ICM_EXISTING_NETWORK']
      return if ex.nil? || ex.empty? || group.children.any? { |c| c.name == ex }
      group.new_model_object('Model Network', ex)
    end
  end

  class << self
    attr_accessor :db, :ui_net, :opened
  end
end

module WSApplication
  def self.ui?
    ENV['FAKE_ICM_UI'] == '1'
  end

  def self.current_network
    return nil unless ui?
    FakeICM.ui_net ||= FakeICM::Network.new
  end

  def self.open(path, _flag)
    FakeICM.opened = path
    FakeICM.db ||= FakeICM::Database.new(path)
  end
end

def fake_icm_rows(net)
  out = {}
  net.rows.each do |t, list|
    out[t] = list.map do |ro|
      vals = {}
      ro.values.each { |k, v| vals[k] = { 'value' => v, 'class' => v.class.name } }
      h = { 'values' => vals }
      h['blob'] = ro.blob.rows.map(&:to_h) if ro.blob && ro.blob.written
      h
    end
  end
  out
end

at_exit do
  path = ENV['FAKE_ICM_DUMP']
  if path && !path.empty?
    data = { 'ui' => WSApplication.ui?, 'opened_path' => FakeICM.opened, 'groups' => [], 'networks' => [] }
    if FakeICM.db
      FakeICM.db.roots.each do |g|
        data['groups'] << { 'name' => g.name, 'children' => g.children.map(&:name) }
        g.children.each do |c|
          next unless c.net
          data['networks'] << { 'group' => g.name, 'name' => c.name, 'commits' => c.commits,
                                'events' => c.net.events, 'rows' => fake_icm_rows(c.net) }
        end
      end
    end
    if FakeICM.ui_net
      data['ui_network'] = { 'events' => FakeICM.ui_net.events, 'rows' => fake_icm_rows(FakeICM.ui_net) }
    end
    File.write(path, JSON.pretty_generate(data))
  end
end
