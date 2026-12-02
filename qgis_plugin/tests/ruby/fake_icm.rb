# Minimal stand-in for the ICM UI Ruby API (WSApplication / network / row objects) used to exercise the generated
# WWNet import and probe scripts without ICM. Test harness only.

class FakeRow
  attr_reader :table, :fields, :writes, :created

  def initialize(net, table, fields = {}, created = true)
    @net = net
    @table = table
    @fields = fields
    @writes = 0
    @created = created
  end

  def [](key)
    @fields[key]
  end

  def []=(key, value)
    raise "Unknown field #{key}" if ENV['FAKE_BAD_FIELD'] == key
    @fields[key] = value
  end

  def key_id
    case @table
    when 'hw_node' then @fields['node_id']
    when 'hw_subcatchment' then @fields['subcatchment_id']
    else "#{@fields['us_node_id']}.#{@fields['link_suffix']}"
    end
  end

  def write
    raise 'Simulated write failure' if ENV['FAKE_FAIL_ID'] && ENV['FAKE_FAIL_ID'] == key_id
    @writes += 1
    @net.register(self)
  end
end

class FakeNet
  attr_reader :tables, :scenarios, :current, :committed, :rolled_back, :begun

  def initialize
    @tables = Hash.new { |h, k| h[k] = {} }
    @scenarios = ['Base']
    @current = 'Base'
    @committed = 0
    @rolled_back = 0
    @begun = 0
    @in_tx = false
  end

  def seed(table, id, fields)
    row = FakeRow.new(self, table, fields, false)
    @tables[table][id] = row
  end

  def register(row)
    @tables[row.table][row.key_id] = row
  end

  def row_object(table, id)
    @tables[table][id]
  end

  def new_row_object(table)
    FakeRow.new(self, table, {}, true)
  end

  def add_scenario(name, _base, _notes)
    @scenarios << name
  end

  def current_scenario=(name)
    raise "Scenario #{name} does not exist" unless @scenarios.include?(name)
    @current = name
  end

  def current_scenario
    @current
  end

  def transaction_begin
    raise 'Transaction already open' if @in_tx
    @in_tx = true
    @begun += 1
  end

  def transaction_commit
    @in_tx = false
    @committed += 1
  end

  def transaction_rollback
    @in_tx = false
    @rolled_back += 1
  end

  def validate(_scenario)
    []
  end
end

module WSApplication
  class << self
    attr_accessor :script_path, :network, :messages
    attr_writer :units

    def current_network
      @network
    end

    def script_file
      @script_path
    end

    def use_user_units=(value)
      @units = value
    end

    def use_user_units
      @units.nil? ? true : @units
    end

    def units_value
      @units
    end

    def version
      'fake 2024.5'
    end

    def message_box(text, buttons = nil, _icon = nil, _flag = nil)
      (@messages ||= []) << text
      puts "[message_box #{buttons}] #{text}"
      buttons == 'YesNo' ? (ENV['FAKE_ANSWER'] || 'Yes') : 'OK'
    end
  end
end
